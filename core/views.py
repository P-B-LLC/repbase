import itertools
import logging
import secrets
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth.hashers import check_password, make_password
from django.core.mail import send_mail
from django.contrib.auth import get_user_model
from django.db import IntegrityError, models, transaction
from django.db.models import (
    Case,
    Count,
    Exists,
    Max,
    OuterRef,
    Prefetch,
    Q,
    Subquery,
    Sum,
    Value,
    When,
)
from django.db.models.functions import Coalesce, Concat, TruncDate
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiParameter,
    extend_schema,
    extend_schema_view,
)
from rest_framework import mixins, pagination, status, viewsets
from rest_framework.exceptions import (
    APIException,
    AuthenticationFailed,
    NotFound,
    PermissionDenied,
    ValidationError,
)
from rest_framework.authtoken.models import Token
from rest_framework.decorators import action
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.generics import RetrieveUpdateDestroyAPIView

from . import rollout
from . import food_sources
from .food_nutrition import food_metadata_snapshot
from .post_publication import publication_media, PublicationMediaError, remove_profile_photo
from .moderation import CONSENT_HEADER_NAME, check_public_content
from .save_recovery import IDEMPOTENCY_KEY_PARAMETER, IdempotentCreateMixin
from .cookbook_serializers import (CookbookDestinationSerializer, CookbookSerializer,
                                   PublishedCookbookSerializer)
from .activities import ACTIVITIES, counts_by_time, label as activity_label, session_trained
from .schedule_sync import (
    delete_schedule_rows,
    lock_schedule_rows,
    lock_workout_days,
    move_schedule_tasks,
    plan_workout_task,
    retitle_workout_tasks,
    schedule_id_for,
    schedules_missing_tasks,
    unplan_workout_task,
)
from .serializers import SessionFinishSerializer, WorkoutCapabilitiesSerializer
from .params import date_param, id_param
from .health_imports import import_health_workouts, lock_health_owner, require_health_connection
from .throttles import (
    FailedSignInLimit,
    ResilientScopedRateThrottle,
    PasswordResetFailureLimit,
    PasswordResetIssueLimit,
    ThrottleByActionMixin,
)
from .videos import ReceivedVideo, VideoUploadParser, attach_video, remove_video
from .publication import (
    PROMPTS,
    checked_prompt,
    hashtags_in,
    lineage_from,
    sound_for,
    take_source_for,
    write_hashtags,
)
from .models import (
    Cookbook,
    CYCLE_MATERIALIZE_DAYS,
    BodyWeightEntry,
    DailyStepCount,
    Gear,
    WorkoutCycleSlot,
    WorkoutCycle,
    Exercise,
    RepbaseUser,
    SessionExercise,
    SessionRoutePoint,
    SetEntry,
    WorkoutExercise,
    FoodEntry,
    FoodMeal,
    Gym,
    NutritionGoal,
    DEFAULT_FOOD_MEAL_COUNT,
    ProfileHighlight,
    ProfilePrompt,
    PlannerCategory,
    PostReport,
    ProfileSocialLink,
    SavedFoodIngredient,
    SavedFoodMeal,
    PlannerEntry,
    WorkoutRecurrence,
    WorkoutSchedule,
    WorkoutSession,
    WorkoutTemplate,
    Block,
    Follow,
    FollowRequest,
    Notification,
    FoodSearchCache,
    PasswordResetCode,
    Personalization,
    Post,
    PostComment,
    CommentReport,
    PostFeedback,
    PostLike,
    PostTried,
    PostMeal,
    PostMealEntry,
    PostPlannerEntry,
    PostVideo,
    PostWorkout,
    PostWorkoutExercise,
    food_meals_for_day,
    notify,
    today_for,
    zone_for,
    normalize_gym_text,
    planner_tasks_for,
    sync_parent_completion,
    PlannerRecurrence,
    PlannerRecurrenceStep,
    EVENT_CATEGORIES,
    TASK_CATEGORIES,
    PLANNER_REPEAT_HORIZON_DAYS,
    SetType,
    performed_sessions,
    materialize_planner_repeats,
    plan_ahead_limit,
    training_day_of,
    plan_recurring_week,
    week_start_for,
)
from .permissions import IsCustomExerciseOwnerOrAdmin
from .serializers import (
    AuthResponseSerializer,
    BodyWeightEntrySerializer,
    DailyStepCountRecordSerializer,
    TrainingStatsSerializer,
    GearSerializer,
    CycleShiftResultSerializer,
    CycleShiftSerializer,
    CycleActivateSerializer,
    ClearScheduleResultSerializer,
    CyclePlanAheadSerializer,
    WorkoutCycleSerializer,
    HealthImportResultSerializer,
    HealthWorkoutImportSerializer,
    DailyStepCountSerializer,
    ExerciseProgressPointSerializer,
    ExerciseSerializer,
    LoginSerializer,
    PublicRepbaseUserSerializer,
    RegisterSerializer,
    RepbaseUserSerializer,
    SessionExerciseSerializer,
    SessionReorderSerializer,
    ActivityLogSerializer,
    PersonalRecordSerializer,
    SessionCardioSerializer,
    SessionRoutePointSerializer,
    SessionRouteUploadSerializer,
    SetEntrySerializer,
    ApplySavedMealSerializer,
    CopyFoodDaySerializer,
    EnsureFoodDaySerializer,
    FollowRequestSerializer,
    FoodEntrySerializer,
    NotificationSerializer,
    NotificationReadSerializer,
    UnreadCountSerializer,
    FoodMealSerializer,
    GymSerializer,
    NutritionGoalSerializer,
    ProfileHighlightSerializer,
    ProfileHighlightsRequestSerializer,
    ProfilePhotoUploadSerializer,
    ProfilePromptSerializer,
    ProfilePromptsRequestSerializer,
    ProfileSocialLinkSerializer,
    ProfileSocialLinksRequestSerializer,
    highlight_payload,
    RecentFoodSerializer,
    SavedFoodMealSerializer,
    PlanWeekSerializer,
    PlannerEntrySerializer,
    PlannerSyncSerializer,
    WorkoutExerciseSerializer,
    WorkoutRecurrenceSerializer,
    WorkoutScheduleSerializer,
    WorkoutSessionSerializer,
    WorkoutTemplateSerializer,
    BlockSerializer,
    CreatePostSerializer,
    PostCommentSerializer,
    FoodSearchResultSerializer,
    FoodDiscoveryResultSerializer,
    PasswordResetConfirmSerializer,
    PersonalizationSerializer,
    PasswordResetRequestSerializer,
    PostSerializer,
    PreviousSetSerializer,
    PostReportResultSerializer,
    ReportPostSerializer,
    SavedMealResultSerializer,
    SavedWorkoutResultSerializer,
    UpdatePostSerializer,
)

logger = logging.getLogger(__name__)

#: Documented on every operation that can publish something.
#:
#: The contract is the canonical description of this API, and it did not
#: mention this header at all. The iOS client works because a hand-written
#: middleware attaches it; a client generated from the contract alone would
#: have had every submission refused with 403 and found nothing here saying
#: why. The name comes from `moderation.CONSENT_HEADER_NAME` rather than being
#: typed again, so the documented header cannot drift from the checked one.
#:
#: Optional rather than required, because that is what is true: a server with
#: moderation disabled never asks for it, and neither does a submission
#: carrying no public-facing text. When it is asked for and missing, the answer
#: is 403 `moderation_consent_required`.
MODERATION_CONSENT_PARAMETER = OpenApiParameter(
    name=CONSENT_HEADER_NAME,
    type=OpenApiTypes.STR,
    location=OpenApiParameter.HEADER,
    required=False,
    description=(
        "Agreement to the current safety-review disclosure, as the version "
        "string the server publishes in MODERATION_CONSENT_VERSION. Required "
        "when moderation is enabled and the submission carries public-facing "
        "text or a photo; the content is not sent for review without it, and "
        "the submission is refused with 403 and code "
        "`moderation_consent_required`. A value from an older disclosure is "
        "refused the same way, because agreement to previous wording is not "
        "agreement to this one."
    ),
)


def home(request):
    return JsonResponse(
        {
            "message": "Welcome to the Repbase API",
            "api": "/api/v1/",
            "schema": "/api/schema/",
            "documentation": "/api/docs/",
            "repbase": "/api/repbase/",
            "admin": "/admin/",
        }
    )


def health(request):
    return JsonResponse({"status": "ok"})


@staff_member_required
def repbase_users(request):
    """Every member, with their email and measurements, for staff only.

    This page was open to anyone. It sits outside the API, so DRF's
    IsAuthenticated default never reached it, and it printed each member's
    email address, height and weight -- the very numbers `shows_height` and
    `shows_weight` exist to withhold -- to whoever asked for /api/repbase/.
    Staff can already read all of it in the admin, so that is the audience it
    keeps; anyone else is sent to sign in there.
    """
    users = RepbaseUser.objects.select_related("user").order_by("-created_at")
    return render(request, "core/repbase_users.html", {"users": users})


User = get_user_model()


def profile_for(user):
    profile, _ = RepbaseUser.objects.get_or_create(user=user)
    return profile


class RegisterView(APIView):
    # Per address rather than per account, which is how throwaway accounts
    # get made in bulk.
    throttle_scope = "register"
    throttle_classes = [ResilientScopedRateThrottle]
    authentication_classes = []
    permission_classes = [AllowAny]

    @extend_schema(request=RegisterSerializer, responses={201: AuthResponseSerializer},
                   parameters=[MODERATION_CONSENT_PARAMETER])
    def post(self, request):
        serializer = RegisterSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        profile = serializer.save()
        token = Token.objects.create(user=profile.user)
        response = AuthResponseSerializer({"token": token.key, "user": profile})
        return Response(response.data, status=status.HTTP_201_CREATED)


class LoginView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]
    # Tighter than anything else. An unlimited password field is the whole
    # attack, and somebody who has genuinely forgotten theirs does not try
    # twenty times inside an hour.
    throttle_scope = "login"
    throttle_classes = [ResilientScopedRateThrottle]

    @extend_schema(request=LoginSerializer, responses={200: AuthResponseSerializer})
    @transaction.atomic
    def post(self, request):
        # Read defensively: a JSON array body has no .get, and a username
        # that is not a string is not a username anyone can be locked out by.
        data = request.data if hasattr(request.data, "get") else {}
        attempted = data.get("username")
        limit = FailedSignInLimit(attempted if isinstance(attempted, str) else "")
        # Before the password is looked at. Past the limit the answer is the
        # same whether the password is right or wrong, so a guessing run
        # learns nothing more from this account until the window passes.
        limit.check()

        # Failures are counted by core.auth_backends.SignInLimitBackend, which
        # every sign-in page shares, so they are not counted again here.
        serializer = LoginSerializer(data=request.data, context={"request": request})
        if not serializer.is_valid():
            raise ValidationError(serializer.errors)
        user = serializer.validated_data["user"]
        user = User.objects.select_for_update().get(pk=user.pk)
        if not user.is_active:
            raise AuthenticationFailed()
        profile = profile_for(user)
        token, _ = Token.objects.get_or_create(user=user)
        response = AuthResponseSerializer({"token": token.key, "user": profile})
        return Response(response.data)


class ServiceUnavailable(APIException):
    """Something upstream is down, and it is not the caller's fault.

    503 rather than 500: the request was fine, the answer is simply not
    available at the moment, and the difference decides whether the app tells
    somebody to try again or that something is broken.
    """

    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_code = "service_unavailable"


def _weekly_goal(owner, week_start):
    """How many sessions this week is meant to hold.

    It used to be however many were on the schedule, which made it a goal that
    could not be missed: whatever you planned became the target, so the card
    read "goal met" the moment the week was laid out and never said anything
    again. A number that moves to wherever you already are is a description,
    not a goal.

    The personalization flow asks for this outright -- "workouts each week" --
    and until now did nothing with the answer. So the answer is the goal.

    An account that has never been through that flow keeps the old behaviour
    rather than dropping to nothing. It is still a weak goal, but it is the
    one that account has always had, and a beta is a bad place to have
    somebody's dashboard change because of a question they were never asked.
    """
    chosen = (
        Personalization.objects.filter(repbase_user=owner)
        .values_list("weekly_target", flat=True)
        .first()
    )
    if chosen is not None:
        return chosen

    return WorkoutSchedule.objects.filter(
        owner=owner,
        scheduled_date__gte=week_start,
        scheduled_date__lt=week_start + timedelta(days=7),
    ).count()


class PersonalizationView(APIView):
    """Read and update what somebody wants from Repbase.

    Created on first read rather than at sign-up, so an account that has never
    finished the flow answers with the defaults instead of a 404 the app would
    have to special-case.
    """

    permission_classes = [IsAuthenticated]

    @extend_schema(responses={200: PersonalizationSerializer})
    def get(self, request):
        return Response(PersonalizationSerializer(self._record(request)).data)

    @extend_schema(
        request=PersonalizationSerializer,
        responses={200: PersonalizationSerializer},
        description="Updates only the answers included in the request.",
    )
    def patch(self, request):
        serializer = PersonalizationSerializer(
            self._record(request), data=request.data, partial=True
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)

    def _record(self, request):
        profile = profile_for(request.user)
        record, _ = Personalization.objects.get_or_create(repbase_user=profile)
        return record


class FoodDiscoverView(APIView):
    """Discover public products; fetch authoritative barcode details on selection."""

    permission_classes = [IsAuthenticated]
    throttle_scope = "food_search"
    throttle_classes = [ResilientScopedRateThrottle]

    @extend_schema(
        operation_id="food_discover_list",
        parameters=[OpenApiParameter(
            name="q", type=str, location=OpenApiParameter.QUERY, required=True,
            description="Submit a food/brand search (two characters minimum), not every keystroke.",
        )],
        responses={200: FoodDiscoveryResultSerializer(many=True)},
        description=(
            "Searches the Open Food Facts index for product identities only. "
            "Candidates contain no nutrition or serving basis. Before offering portions "
            "or logging, resolve the source_id barcode with food/search. Attribute Open Food Facts (ODbL)."
        ),
    )
    def get(self, request):
        term = FoodSearchCache.normalize(request.query_params.get("q", ""))[:100].strip()
        if len(term) < 2:
            return Response([])
        try:
            foods = food_sources.cached_lookup(term, discovery=True)
        except food_sources.FoodSourceUnavailable as error:
            return food_unavailable(error)
        return Response(FoodDiscoveryResultSerializer(foods, many=True).data)


def food_unavailable(error):
    detail = (
        "The food database is busy. Please retry shortly, or reuse a food you "
        "have logged before."
    ) if error.retry_after is not None else (
        "The food database could not be reached. You can still reuse a "
        "food you have logged before, or enter one by hand."
    )
    response = Response({"detail": detail}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
    if error.retry_after is not None:
        response["Retry-After"] = str(error.retry_after)
    return response


class FoodSearchView(APIView):
    """Cached Open Food Facts search/barcodes without forwarding user identity."""

    permission_classes = [IsAuthenticated]
    throttle_scope = "food_search"
    throttle_classes = [ResilientScopedRateThrottle]

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="q",
                type=str,
                location=OpenApiParameter.QUERY,
                required=True,
                description="Submit a food/brand search (two characters minimum), or barcode: followed by a GTIN-8/12/13/14 product barcode. Do not search on every keystroke.",
            )
        ],
        responses={200: FoodSearchResultSerializer(many=True)},
        description=(
            "Searches Open Food Facts or looks up a product barcode. Only records with "
            "complete calories and macros are returned. Results are cached; empty means "
            "not found or incomplete nutrition. Attribute Open Food Facts (ODbL)."
        ),
    )
    def get(self, request):
        # Cut to what anybody types into a search box. The cache column holds
        # 200, and a longer term reached PostgreSQL as a 500 after spending
        # two calls of the allowance every user shares.
        term = FoodSearchCache.normalize(request.query_params.get("q", ""))[:100].strip()
        if len(term) < 2:
            return Response([])

        try:
            food_sources.cache_key(term)
        except ValueError as error:
            raise ValidationError({"q": str(error)})

        try:
            foods = food_sources.cached_lookup(term)
        except food_sources.FoodSourceUnavailable as error:
            return food_unavailable(error)
        return Response(FoodSearchResultSerializer(foods, many=True).data)


class AfterResponse(Response):
    """A response that runs `then` once it has been sent.

    WSGI servers call `close()` after the last byte is written, so the client
    has its answer by the time `then` starts; Django's test client calls it
    before returning, so tests see the work done. `then` must not raise into
    the server: a failure is logged and the response has already gone.
    """

    def __init__(self, then, **kwargs):
        super().__init__(**kwargs)
        self._then = then

    def close(self):
        then, self._then = self._then, None
        try:
            if then is not None:
                then()
        except Exception:
            logger.exception("Work after a response failed")
        finally:
            super().close()


class PasswordResetRequestView(APIView):
    """Send a code to an address, if it belongs to somebody.

    Always answers 204, whether or not it found an account. The alternative
    tells an unauthenticated caller which email addresses are registered here,
    which is worth more to somebody enumerating a userbase than the clearer
    message is worth to a person who mistyped their own address.

    Any code already outstanding for that account is spent first, so asking
    twice does not leave two live codes.
    """

    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_scope = "password_reset"
    throttle_classes = [ResilientScopedRateThrottle]

    @extend_schema(
        request=PasswordResetRequestSerializer,
        responses={204: None},
        description=(
            "Emails a six digit reset code. Answers 204 whether or not the "
            "address belongs to an account."
        ),
    )
    def post(self, request):
        payload = PasswordResetRequestSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        email = payload.validated_data["email"]

        # Answered before anything is looked up. Finding the account, hashing
        # a code and handing a message to the mail provider take hundreds of
        # milliseconds, and only for an address that has an account -- so a
        # 204 that waited for them said, by when it arrived, exactly what its
        # body is careful not to. The work runs once the answer has gone.
        return AfterResponse(lambda: self.send_code(email), status=status.HTTP_204_NO_CONTENT)

    @staticmethod
    def send_code(email):
        # Per email address, from anywhere, and counted before the lookup so
        # an address with no account is counted the same. Past the limit the
        # request is dropped silently: the 204 has already gone, and saying
        # anything different would say the address is being targeted.
        issued = PasswordResetIssueLimit(email)
        if issued.exceeded():
            return
        issued.record()
        user = User.objects.filter(email__iexact=email).first()
        if user is None:
            return
        with transaction.atomic():
            PasswordResetCode.objects.filter(
                user=user, used_at__isnull=True
            ).update(used_at=timezone.now())

            code = f"{secrets.randbelow(1_000_000):06d}"
            issued = PasswordResetCode.objects.create(
                user=user,
                code_hash=make_password(code),
                expires_at=timezone.now() + PasswordResetCode.LIFETIME,
            )
        minutes = int(PasswordResetCode.LIFETIME.total_seconds() // 60)
        try:
            send_mail(
                # Rytivo, not Repbase. This is the one email the product
                # sends, it goes to someone who is already locked out, and
                # a code arriving under a name they have never seen reads
                # like the phishing attempt they should be watching for.
                # The repo and the Python package keep the old name; what
                # a user is shown does not have to.
                subject="Your Rytivo reset code",
                message=(
                    f"Your Rytivo password reset code is {code}.\n\n"
                    f"It works once and expires in {minutes} minutes. "
                    "If you did not ask to reset your password, you can "
                    "ignore this email and nothing will change."
                ),
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[user.email],
                fail_silently=False,
            )
        except Exception:
            # The row is committed before the send, so a provider that
            # refuses the message would otherwise leave a live code
            # nobody received: an account with a reset outstanding and no
            # way to reach it. Spend it, so asking again issues a fresh
            # one rather than colliding with a ghost.
            PasswordResetCode.objects.filter(
                pk=issued.pk, used_at__isnull=True
            ).update(used_at=timezone.now())
            # And tell the caller nothing: the 204 has already gone. A
            # failure that reached them could only ever happen for an
            # address that has an account, which is exactly the difference
            # this endpoint exists to hide -- it would turn a mail outage
            # into the account enumerator the 204 was written to prevent.
            # The operator finds out from this log and from
            # `manage.py check --deploy`. A stranger finds out nothing.
            logger.exception("Password reset email could not be sent")


class PasswordResetConfirmView(APIView):
    """Set a new password with a code.

    On success every existing token is deleted and a fresh one issued. Someone
    resetting a password has often lost control of the account, and leaving
    the old sessions signed in would leave whoever they are worried about
    signed in too.
    """

    authentication_classes = []
    permission_classes = [AllowAny]
    # Its own scope, wider than asking for a code. Sharing one budget with the
    # request endpoint capped the pair at six calls an hour between them, so
    # the five wrong guesses the model allows could never actually be made.
    throttle_scope = "password_reset_confirm"
    throttle_classes = [ResilientScopedRateThrottle]

    @extend_schema(
        request=PasswordResetConfirmSerializer,
        responses={200: AuthResponseSerializer},
        description=(
            "Sets a new password using the emailed code, signs every other "
            "session out, and returns a fresh token."
        ),
    )
    def post(self, request):
        payload = PasswordResetConfirmSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        email = payload.validated_data["email"]
        submitted = payload.validated_data["code"]

        invalid = ValidationError(
            {"code": "That code is wrong or has expired. Ask for a new one."}
        )

        # Across every code issued for this address, not only the live one:
        # a fresh code must not buy fresh guesses. Kept for addresses with
        # no account too, so a 429 here says nothing about whether one exists.
        failures = PasswordResetFailureLimit(email)
        failures.check()

        user = User.objects.filter(email__iexact=email).first()
        if user is None:
            # The same words as a wrong code, for the same reason the request
            # endpoint says nothing: an address that is not registered should
            # not be distinguishable from one that is.
            failures.record()
            raise invalid

        with transaction.atomic():
            user = User.objects.select_for_update().get(pk=user.pk)
            if not user.is_active:
                raise invalid
            entry = (
                PasswordResetCode.objects.select_for_update()
                .filter(user=user, used_at__isnull=True)
                .order_by("-created_at")
                .first()
            )
            live = entry is not None and entry.is_live
            correct = live and check_password(submitted, entry.code_hash)

            if live and not correct:
                entry.attempts += 1
                # Spent rather than merely counted, so the ceiling cannot be
                # walked around by asking for the row again.
                if entry.attempts >= PasswordResetCode.MAX_ATTEMPTS:
                    entry.used_at = timezone.now()
                entry.save(update_fields=["attempts", "used_at"])

            if correct:
                entry.used_at = timezone.now()
                entry.save(update_fields=["used_at"])

                user.set_password(payload.validated_data["new_password"])
                user.save(update_fields=["password"])

                # Lock before Django collects cascading device registrations.
                list(Token.objects.select_for_update().filter(user=user))
                Token.objects.filter(user=user).delete()
                token = Token.objects.create(user=user)

        # Outside the transaction on purpose. Raising from inside it rolls the
        # block back, which would undo the attempt counter with the same
        # exception that was supposed to record it -- a ceiling that resets
        # itself on every wrong guess is not a ceiling.
        if not correct:
            failures.record()
            raise invalid

        # Whoever reset the password has shown they hold the mailbox, so the
        # failed sign-ins somebody else racked up against this name no longer
        # stand between its owner and the account.
        FailedSignInLimit(user.username).clear()
        failures.clear()

        profile = profile_for(user)
        return Response(
            AuthResponseSerializer({"token": token.key, "user": profile}).data
        )


class RotateTokenView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(request=None, responses={200: AuthResponseSerializer})
    @transaction.atomic
    def post(self, request):
        fresh_user = User.objects.select_for_update().get(pk=request.user.pk)
        if not fresh_user.is_active:
            raise AuthenticationFailed()
        if isinstance(request.auth, Token):
            current = Token.objects.select_for_update().filter(pk=request.auth.pk).first()
            if current is None:
                raise AuthenticationFailed()
            current.delete()
        else:
            list(Token.objects.select_for_update().filter(user=request.user))
            Token.objects.filter(user=request.user).delete()
        token = Token.objects.create(user=request.user)
        profile = profile_for(request.user)
        response = AuthResponseSerializer({"token": token.key, "user": profile})
        return Response(response.data)


class LogoutView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(request=None, responses={204: None})
    @transaction.atomic
    def post(self, request):
        tokens = Token.objects.filter(user=request.user)
        if isinstance(request.auth, Token):
            tokens = tokens.filter(pk=request.auth.pk)
        list(tokens.select_for_update())
        tokens.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


@extend_schema_view(
    put=extend_schema(parameters=[MODERATION_CONSENT_PARAMETER]),
    patch=extend_schema(parameters=[MODERATION_CONSENT_PARAMETER]),
)
class MeView(RetrieveUpdateDestroyAPIView):
    serializer_class = RepbaseUserSerializer
    permission_classes = [IsAuthenticated]

    def get_object(self):
        return profile_for(self.request.user)

    def perform_update(self, serializer):
        """Opening a profile grants whatever was still waiting on it.

        Anybody could follow an open profile without asking, so leaving the
        requests pending would keep people out of something that is no longer
        shut -- and would ask the owner to answer questions that have stopped
        being questions.
        """
        was_closed = not serializer.instance.is_profile_public
        profile = serializer.save()
        if was_closed and profile.is_profile_public:
            pending = FollowRequest.objects.filter(target=profile)
            # Not a request from across a block: opening a profile is not
            # unblocking anybody.
            granted = without_blocked_authors(profile, pending, "requester")
            Follow.objects.bulk_create(
                [
                    Follow(follower_id=row.requester_id, following=profile)
                    for row in granted
                ],
                ignore_conflicts=True,
            )
            pending.delete()

    @transaction.atomic
    def perform_destroy(self, instance):
        # Deleting the auth user cascades through the Repbase profile and every
        # account-owned resource. It also invalidates all authentication tokens.
        list(Token.objects.select_for_update().filter(user=self.request.user))
        self.request.user.delete()


class MePromptsView(APIView):
    """The questions the signed-in user has answered."""

    permission_classes = [IsAuthenticated]

    @extend_schema(responses={200: ProfilePromptSerializer(many=True)})
    def get(self, request):
        profile = profile_for(request.user)
        return Response(
            ProfilePromptSerializer(profile.prompts.all(), many=True).data
        )

    @extend_schema(
        parameters=[MODERATION_CONSENT_PARAMETER],
        request=ProfilePromptsRequestSerializer,
        responses={200: ProfilePromptSerializer(many=True)},
        description=(
            "Replace every answered question with the set sent. Sending an "
            "empty list clears them."
        ),
    )
    def put(self, request):
        serializer = ProfilePromptsRequestSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        profile = profile_for(request.user)

        with transaction.atomic():
            # Replaced wholesale rather than reconciled. Three rows is not
            # worth a diff, and a reconcile that goes wrong leaves an answer
            # on a profile whose owner has already stopped seeing it.
            profile.prompts.all().delete()
            ProfilePrompt.objects.bulk_create([
                ProfilePrompt(
                    owner=profile,
                    question=entry["question"],
                    answer=entry["answer"],
                    position=index + 1,
                )
                for index, entry in enumerate(serializer.validated_data["prompts"])
            ])

        return Response(
            ProfilePromptSerializer(profile.prompts.all(), many=True).data
        )


class MeSocialLinksView(APIView):
    """The outbound accounts on the signed-in user profile.

    Only ever this user own: the route carries no id, and the profile is read
    from the token. There is no shape of request that addresses somebody
    else links, which is a stronger guarantee than a permission check on one.
    """

    permission_classes = [IsAuthenticated]

    @extend_schema(responses={200: ProfileSocialLinkSerializer(many=True)})
    def get(self, request):
        profile = profile_for(request.user)
        return Response(
            ProfileSocialLinkSerializer(profile.social_links.all(), many=True).data
        )

    @extend_schema(
        parameters=[MODERATION_CONSENT_PARAMETER],
        request=ProfileSocialLinksRequestSerializer,
        responses={200: ProfileSocialLinkSerializer(many=True)},
        description=(
            "Replace every social link with the set sent. Each entry may carry "
            "a full https URL or a bare handle; a handle is turned into that "
            "platform canonical URL. Sending an empty list removes them all."
        ),
    )
    def put(self, request):
        serializer = ProfileSocialLinksRequestSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        profile = profile_for(request.user)

        with transaction.atomic():
            # Replaced wholesale rather than reconciled, as the prompts are.
            # Six rows is not worth a diff, and a reconcile that goes wrong
            # leaves a link on a profile whose owner has stopped seeing it.
            profile.social_links.all().delete()
            ProfileSocialLink.objects.bulk_create([
                ProfileSocialLink(
                    owner=profile,
                    platform=entry["platform"],
                    url=entry["url"],
                    handle=entry["handle"],
                    position=index + 1,
                )
                for index, entry in enumerate(
                    serializer.validated_data["social_links"]
                )
            ])

        return Response(
            ProfileSocialLinkSerializer(profile.social_links.all(), many=True).data
        )


class MeHighlightsView(APIView):
    """The lifts the signed-in user has chosen to show."""

    permission_classes = [IsAuthenticated]

    @extend_schema(responses={200: ProfileHighlightSerializer(many=True)})
    def get(self, request):
        profile = profile_for(request.user)
        highlights = profile.highlights.all()
        return Response(
            ProfileHighlightSerializer(
                [highlight_payload(highlight) for highlight in highlights],
                many=True,
            ).data
        )

    @extend_schema(
        request=ProfileHighlightsRequestSerializer,
        responses={200: ProfileHighlightSerializer(many=True)},
        description=(
            "Replace the featured lifts with the exercises sent, in the order "
            "sent. An empty list clears them."
        ),
    )
    def put(self, request):
        serializer = ProfileHighlightsRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        profile = profile_for(request.user)
        wanted = serializer.validated_data["highlights"]

        with transaction.atomic():
            # Replaced wholesale rather than reconciled: three rows is not
            # worth a diff, and the screen behind this edits all of them.
            profile.highlights.all().delete()
            ProfileHighlight.objects.bulk_create([
                ProfileHighlight(
                    owner=profile,
                    lift=entry["lift"],
                    manual_weight_kg=entry.get("manual_weight_kg"),
                    manual_reps=entry.get("manual_reps"),
                    position=index + 1,
                )
                for index, entry in enumerate(wanted)
            ])

        highlights = profile.highlights.all()
        return Response(
            ProfileHighlightSerializer(
                [highlight_payload(highlight) for highlight in highlights],
                many=True,
            ).data
        )


class MePhotoView(APIView):
    """The signed-in user's profile photo."""

    permission_classes = [IsAuthenticated]

    @property
    def throttle_scope(self):
        # An upload is decoded in full and sent for review; removing one is not.
        return "photo" if self.request.method == "PUT" else None

    @extend_schema(
        parameters=[MODERATION_CONSENT_PARAMETER],
        request=ProfilePhotoUploadSerializer,
        responses={200: RepbaseUserSerializer},
        description="Replace the profile photo. Any previous file is deleted.",
    )
    def put(self, request):
        serializer = ProfilePhotoUploadSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        try:
            profile = serializer.save_to(profile_for(request.user))
        except PublicationMediaError:
            raise ServiceUnavailable("Your photo was not saved because storage is unavailable. Please retry.")
        return Response(
            RepbaseUserSerializer(profile, context={"request": request}).data
        )

    @extend_schema(
        responses={200: RepbaseUserSerializer},
        description="Remove the profile photo.",
    )
    def delete(self, request):
        profile = remove_profile_photo(profile_for(request.user))
        return Response(
            RepbaseUserSerializer(profile, context={"request": request}).data
        )


@extend_schema_view(
    list=extend_schema(
        parameters=[
            OpenApiParameter(
                name="search",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description=(
                    "Find people by username or name, ignoring case. A leading "
                    "@ is ignored, and a query with a space is matched against "
                    "the full name, so \"aaron pio\" finds the person "
                    "\"aaron\" and \"pio\" alone would each find as well. "
                    "Omitted, the list is everybody."
                ),
            )
        ],
        description=(
            "Everybody, or the people matching a search.\n\n"
            "Never the viewer themself, and never anyone on either side of a "
            "block: the point of the list is people worth reaching, and "
            "neither of those is."
        ),
    )
)
class RepbaseUserViewSet(ThrottleByActionMixin, viewsets.ReadOnlyModelViewSet):
    queryset = (
        RepbaseUser.objects.select_related("user")
        .prefetch_related("prompts", "social_links")
        .order_by("-created_at")
    )
    serializer_class = PublicRepbaseUserSerializer
    permission_classes = [IsAuthenticated]
    # Mass-following is how a spam account announces itself to everybody,
    # and each follow notifies somebody.
    action_throttle_scopes = {"follow": "follow"}

    def get_queryset(self):
        # A suspended account is gone from every route, by id as well as from
        # search. Suspension already hid its posts and comments, but its
        # profile -- name, photo, bio, often the very thing it was suspended
        # for -- was still listed and served. Reinstating brings it back.
        queryset = super().get_queryset().filter(user__is_active=True)
        if self.action != "list":
            # Retrieval is by id and stays answerable. Hiding a blocked
            # person's row here would turn a profile the app can already
            # navigate to into a 404 partway through a tap.
            return queryset

        viewer = profile_for(self.request.user)
        queryset = without_blocked_authors(viewer, queryset.exclude(pk=viewer.pk), "pk")

        search = (self.request.query_params.get("search") or "").strip()
        # A handle is written with one and stored without.
        search = search.lstrip("@").strip()
        if not search:
            return queryset

        # Annotated rather than matched field by field: a first and last name
        # are two columns, and somebody typing the whole name is searching for
        # a person, not for either column. Without this "aaron pio" matched
        # nothing while both halves matched on their own, which reads as the
        # search being broken by knowing more.
        return queryset.annotate(
            searchable_full_name=Concat(
                "user__first_name", Value(" "), "user__last_name"
            )
        ).filter(
            Q(user__username__icontains=search)
            | Q(user__first_name__icontains=search)
            | Q(user__last_name__icontains=search)
            | Q(searchable_full_name__icontains=search)
        )

    @extend_schema(
        methods=["POST"],
        request=None,
        responses={201: None, 200: None, 202: None, 409: None},
        description=(
            "Follow this user. Following again changes nothing and answers 200, "
            "so a double tap is not an error. A profile that is not public "
            "answers 202 instead: nothing has been followed, and a request is "
            "waiting for its owner to answer."
        ),
    )
    @extend_schema(
        methods=["DELETE"],
        request=None,
        responses={204: None},
        description="Stop following this user.",
    )
    @action(detail=True, methods=["post", "delete"])
    def follow(self, request, pk=None):
        """Follow or unfollow, from the one place the button lives.

        Unfollowing something you were not following is not an error. The button
        said "following", the user pressed it, and afterwards they are not; a
        404 would ask the client to handle a state it cannot see and does not
        care about.

        A block between the two people is refused out loud instead of being
        accepted and silently ignored. It does tell the blocked person a block
        exists, which is a real disclosure; the alternative is storing a follow
        that will never show them a post, so the app draws "following" forever
        over a relationship that does nothing. Hiding it properly would mean
        hiding the profile too, which increment 1 does not do.
        """
        target = self.get_object()
        follower = profile_for(request.user)

        if request.method == "DELETE":
            Follow.objects.filter(follower=follower, following=target).delete()
            # Withdrawing an unanswered request is the same gesture as
            # unfollowing, and the button is the same button.
            FollowRequest.objects.filter(
                requester=follower, target=target
            ).delete()
            return Response(status=status.HTTP_204_NO_CONTENT)

        if target == follower:
            # The model forbids it too; caught here so the client gets a 400
            # rather than an integrity error out of the database.
            raise ValidationError({"detail": "You cannot follow yourself."})
        if Block.objects.filter(
            Q(blocker=follower, blocked=target) | Q(blocker=target, blocked=follower)
        ).exists():
            return Response(
                {"detail": "A block stands between these two people."},
                status=status.HTTP_409_CONFLICT,
            )
        already_follows = Follow.objects.filter(
            follower=follower, following=target
        ).exists()
        if not target.is_profile_public and not already_follows:
            # A closed profile is asked rather than taken. 202 rather than 201
            # because nothing has been followed yet, and the client has to be
            # able to tell those apart to draw the right word on the button.
            FollowRequest.objects.get_or_create(
                requester=follower, target=target
            )
            notify(target, follower, Notification.Kind.FOLLOW_REQUEST)
            return Response(status=status.HTTP_202_ACCEPTED)

        _, created = Follow.objects.get_or_create(follower=follower, following=target)
        if created:
            notify(target, follower, Notification.Kind.FOLLOW)
        return Response(status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)

    def _reader_may_read(self, target):
        """Whether the person asking may see what hangs off this profile.

        The same rule `PublicRepbaseUserSerializer` applies to the profile
        itself -- open, your own, or one you follow -- plus a block in either
        direction, which is somebody refusing to appear to the other.

        The profile row already empties itself for a reader who fails this.
        The three lists below did not: a closed profile's best lifts, and who
        it follows and is followed by, were served to any signed-in stranger
        who knew the id. Those lists are as much the profile as the bio is.
        """
        viewer = profile_for(self.request.user)
        if target.pk == viewer.pk:
            return True
        if Block.objects.filter(
            Q(blocker=viewer, blocked=target) | Q(blocker=target, blocked=viewer)
        ).exists():
            return False
        if target.is_profile_public:
            return True
        return Follow.objects.filter(follower=viewer, following=target).exists()

    @extend_schema(
        responses={200: ProfileHighlightSerializer(many=True)},
        description=(
            "The lifts this user features, each with the best set they have "
            "logged of it. Its own request because every highlight costs a "
            "look through their set history."
        ),
    )
    @action(detail=True, methods=["get"], pagination_class=None)
    def highlights(self, request, pk=None):
        target = self.get_object()
        if not self._reader_may_read(target):
            # Empty rather than refused, for the reason the closed profile is
            # emptied rather than dropped: the app asks for this beside the
            # profile, and a 403 here would be an error screen over a page
            # that is otherwise drawn as a closed door.
            return Response([])
        highlights = target.highlights.all()
        return Response(
            ProfileHighlightSerializer(
                [highlight_payload(highlight) for highlight in highlights],
                many=True,
            ).data
        )

    @extend_schema(responses=PublicRepbaseUserSerializer(many=True))
    @action(detail=True, methods=["get"])
    def followers(self, request, pk=None):
        """Who follows this user, most recent first.

        Paged, unlike the gym member list this otherwise resembles: a gym holds
        the people who train there and a well-followed account holds orders of
        magnitude more.

        Paged over the follow rows rather than over the profiles, because
        RepbaseUser has no Meta.ordering — paginating it would slice an
        unordered result and hand the same person to two different pages. The
        follows are ordered by when they were made, which is also the order this
        list wants.

        A block cannot leave a stale row here: making one deletes the follows
        both ways, and the follow action refuses to remake them.
        """
        target = self.get_object()
        follows = (
            Follow.objects.filter(following=target, follower__user__is_active=True)
            .select_related("follower__user", "follower__gym")
            .prefetch_related("follower__disciplines")
        )
        if not self._reader_may_read(target):
            # An empty page in the usual shape, so a client pages through it
            # exactly as it would a profile nobody follows.
            follows = follows.none()
        page = self.paginate_queryset(follows)
        people = [follow.follower for follow in page]
        # get_serializer, not the bare serializer class: it carries the request
        # in context, without which every profile photo comes back as a relative
        # URL the app cannot load.
        return self.get_paginated_response(self.get_serializer(people, many=True).data)

    @extend_schema(responses=PublicRepbaseUserSerializer(many=True))
    @action(detail=True, methods=["get"])
    def following(self, request, pk=None):
        """Who this user follows, most recently followed first."""
        target = self.get_object()
        follows = (
            Follow.objects.filter(follower=target, following__user__is_active=True)
            .select_related("following__user", "following__gym")
            .prefetch_related("following__disciplines")
        )
        if not self._reader_may_read(target):
            follows = follows.none()
        page = self.paginate_queryset(follows)
        people = [follow.following for follow in page]
        return self.get_paginated_response(self.get_serializer(people, many=True).data)


#: The longest exercise search worth running. Longer text is cut, not refused:
#: a picker sends whatever is in the box, and an error there helps nobody.
MAX_EXERCISE_SEARCH_LENGTH = 100


def exercises_named(queryset, name, profile):
    """The exercises in `queryset` that go by `name`, the one to use first.

    Matched the way the app matches names: ignoring case and surrounding
    space. In this order, which is what `?name=` answers in and what saving a
    workout from a post files its sets under:

    1. The reader's own. Once the shared library holds a "Bench Press",
       somebody who made their own years ago would otherwise have new sets
       filed under the shared one -- splitting their history, records and
       progress chart in two, by nothing they did.
    2. A shared exercise of that name.
    3. A shared exercise with that name among its aliases. Adopting the
       library renamed older shared rows -- "Bench Press" became "Bench Press
       (Barbell)", the old name kept as an alias -- and app builds from before
       then still look an exercise up by the old name, making a private one
       when nothing comes back: the same split, on every workout saved.

    Aliases are matched through `search_text`, one lower-cased name or alias
    per line, as a whole line of it -- a JSON lookup on `aliases` has no
    SQLite implementation, and would be case-sensitive on PostgreSQL. A name
    with a line break in it could only match across two aliases, so it is
    matched by name alone. A custom exercise is only ever found by its name:
    its aliases are the library's to write, and it has none.
    """
    name = name.strip()
    matches = Q(name__iexact=name)
    if name and "\n" not in name:
        queryset = queryset.alias(
            alias_lines=Concat(
                Value("\n"), "search_text", Value("\n"),
                output_field=models.TextField(),
            )
        )
        matches |= Q(created_by__isnull=True, alias_lines__icontains=f"\n{name.lower()}\n")
    return queryset.filter(matches).order_by(
        Case(
            When(created_by=profile, then=Value(0)),
            When(name__iexact=name, then=Value(1)),
            default=Value(2),
        ),
        "name",
        "pk",
    )


@extend_schema_view(
    list=extend_schema(
        parameters=[
            OpenApiParameter(
                name="name",
                type=str,
                location=OpenApiParameter.QUERY,
                description=(
                    "Return only exercises with this exact name, matched "
                    "without regard to case or surrounding space. Lets a "
                    "client resolve one exercise instead of reading every "
                    "page of the catalogue to find it."
                ),
            ),
            OpenApiParameter(
                name="search",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description=(
                    "Return only exercises whose name or one of whose aliases "
                    "contains this, ignoring case and surrounding space, for a "
                    "picker that narrows as the person types. Blank is the "
                    "same as omitted. Only the first "
                    f"{MAX_EXERCISE_SEARCH_LENGTH} characters are used. "
                    "Combines with every other filter."
                ),
            ),
            OpenApiParameter(
                name="mine",
                type=OpenApiTypes.BOOL,
                location=OpenApiParameter.QUERY,
                description=(
                    "`true` returns only the exercises the reader created, "
                    "leaving out the shared catalogue. `false` or omitted "
                    "returns both. Anything else is a 400."
                ),
            ),
            *(
                OpenApiParameter(
                    name=name,
                    type=OpenApiTypes.STR,
                    location=OpenApiParameter.QUERY,
                    description=description,
                )
                for name, description in (
                    ("equipment", "Return only exercises using this equipment (`barbell`, `dumbbell`, ...), ignoring case."),
                    ("category", "Return only exercises in this library category, ignoring case."),
                    ("pattern", "Return only exercises with this movement pattern, ignoring case."),
                    ("muscle", "Return only exercises with this among their primary muscles (`chest`, `lats`, ...), ignoring case."),
                )
            ),
        ]
    )
)
class ExerciseViewSet(viewsets.ModelViewSet):
    queryset = Exercise.objects.all()
    serializer_class = ExerciseSerializer
    permission_classes = [IsAuthenticated, IsCustomExerciseOwnerOrAdmin]

    def get_queryset(self):
        queryset = super().get_queryset().select_related("created_by")
        # The shared catalogue and the reader's own, for superusers too: a
        # custom exercise is its creator's private vocabulary, and nobody
        # else's picker should offer it.
        profile = profile_for(self.request.user)
        queryset = queryset.filter(
            Q(created_by__isnull=True) | Q(created_by=profile)
        )
        # Without this a client reads the whole catalogue to find one row, on
        # every workout save. The app takes the first match, so the order is
        # the point; see exercises_named.
        name = self.request.query_params.get("name")
        if name:
            queryset = exercises_named(queryset, name, profile)
        if self.action != "list":
            # Discovery narrows the list only. A stray query string on a
            # detail URL must not turn an exercise the reader can open into a
            # 404, and a create reads nothing back through this.
            return queryset
        # Cut before it reaches the database, as the food search is: nobody
        # types a hundred characters into an exercise picker, and a contains
        # match on a megabyte of text is work for nothing.
        search = (self.request.query_params.get("search") or "").strip()
        search = search[:MAX_EXERCISE_SEARCH_LENGTH].strip()
        if search:
            # The name and every alias, through the one column the library
            # sync and Exercise.save() keep for it. The name is asked too, so
            # a row written around save() still turns up under its own name.
            queryset = queryset.filter(
                Q(search_text__icontains=search.lower()) | Q(name__icontains=search)
            )
        # Exact filters over the library's own vocabulary. Custom exercises
        # carry none of it, so any of these leaves them out.
        for param, column in (
            ("equipment", "equipment"),
            ("category", "category"),
            ("pattern", "movement_pattern"),
        ):
            value = (self.request.query_params.get(param) or "").strip()
            if value:
                queryset = queryset.filter(**{f"{column}__iexact": value})
        muscle = (self.request.query_params.get("muscle") or "").strip().lower()
        if muscle:
            # `|chest|` within `|chest|triceps|`: an exact match on one muscle
            # of the list, on SQLite and PostgreSQL alike. A `|` in the value
            # could only reach across two muscles, so it matches nothing.
            if "|" in muscle:
                queryset = queryset.none()
            else:
                queryset = queryset.filter(primary_muscle_index__contains=f"|{muscle}|")
        mine = self.request.query_params.get("mine")
        if mine is not None:
            wanted = mine.strip().lower()
            if wanted in ("true", "1"):
                queryset = queryset.filter(created_by=profile)
            elif wanted not in ("false", "0"):
                # Refused rather than guessed at, like `from_following` on the
                # post list: a typo quietly returning the whole catalogue looks
                # like a filter that works.
                raise ValidationError({"mine": "Use true or false."})
        return queryset

    def perform_create(self, serializer):
        serializer.save(created_by=profile_for(self.request.user))


class OwnedViewSetMixin:
    owner_lookup = "owner"

    def owner_profile(self):
        return profile_for(self.request.user)

    def scope_to_owner(self, queryset):
        # Everybody, superusers included. A superuser bypass here once let a
        # superuser's token read, edit and delete every account's workouts,
        # meals, sessions, routes and body weight through this API, and put
        # all of it in that superuser's own lists. Staff who need to look at
        # somebody else's records do it in the admin, which is audited and
        # permission-checked; through the app, an account is an account.
        return queryset.filter(**{self.owner_lookup: self.owner_profile()})


class WorkoutTemplateViewSet(IdempotentCreateMixin, OwnedViewSetMixin, viewsets.ModelViewSet):
    queryset = WorkoutTemplate.objects.prefetch_related(
        "workout_exercises__exercise"
    ).select_related("owner")
    serializer_class = WorkoutTemplateSerializer
    permission_classes = [IsAuthenticated]

    @extend_schema(operation_id="workouts_capabilities_retrieve", responses=WorkoutCapabilitiesSerializer)
    @action(detail=False, methods=["get"])
    def capabilities(self, request):
        return Response({"planned_sets_version": 1})

    def perform_update(self, serializer):
        with transaction.atomic():
            lock_schedule_rows(WorkoutSchedule.objects.filter(
                owner=serializer.instance.owner, workout=serializer.instance
            ))
            # Schedule editing locks its schedules/planner rows first. Keep
            # that order before taking the parent lock shared with session
            # snapshots and exercise-plan writes; never wait on a schedule
            # while already holding its parent template lock.
            get_object_or_404(WorkoutTemplate.objects.select_for_update(), pk=serializer.instance.pk)
            old_name = WorkoutTemplate.objects.values_list("name", flat=True).get(pk=serializer.instance.pk)
            saved = serializer.save()
            # The calendar shows the workout by name. A title somebody chose
            # and a finished task's title are kept.
            retitle_workout_tasks(saved, old_name)

    def perform_destroy(self, instance):
        """Deletes a saved workout, unless a rotation in effect is built out of it.

        A rotation stores its own length and gives each slot a position, so a
        slot vanishing underneath it leaves a rotation claiming eight days with
        seven left -- a shape nothing else in the app knows how to read. The
        database would do exactly that, quietly, because the slot cascades.

        So this refuses and names the rotation. The alternative is repairing
        the rotation on the user's behalf, which means choosing what their
        training week becomes; that is their decision and there is a screen
        for making it.

        Only a rotation with days still to come counts: one running, or one
        starting later. Deleting or replacing a rotation closes it rather than
        erasing it, so its slots go on naming the workout -- and counting
        those made the workout undeletable for good, refused in the name of a
        rotation the rotations list no longer shows. A closed one's slot
        cascading changes no day anybody will train.

        Everything else the delete takes is fair. The days it was planned on
        and any weekly repeat of it go with it -- they are plans made of this
        workout and mean nothing without it -- and so does every unfinished
        calendar task for it, or the calendar and Home would go on asking for
        a workout that no longer exists. Sessions already trained and tasks
        already ticked off survive and are unlinked: they are records.
        """
        today = today_for(instance.owner)
        rotations = list(
            WorkoutCycle.objects.filter(
                slots__workout=instance, owner=instance.owner
            )
            # A rotation covers [effective_from, effective_until), so it has
            # a day from today on when it is open-ended or ends after both.
            # Ending after today alone is not enough: one deleted before it
            # began is closed on its own first day, and has no days at all.
            .filter(
                Q(effective_until__isnull=True)
                | (
                    Q(effective_until__gt=today)
                    & Q(effective_until__gt=models.F("effective_from"))
                )
            )
            .values_list("name", flat=True)
            # order_by() clears the model default first. Django adds every
            # ordering column to the SELECT, so DISTINCT was deduplicating on
            # (name, created_at) and two rotations sharing a name both
            # survived -- the message read "Run and Swim, Run and Swim".
            .order_by()
            .distinct()
        )
        if rotations:
            named = ", ".join(rotations)
            raise ValidationError(
                {
                    "workout": (
                        f"This workout is part of {named}. Change the rotation "
                        f"before deleting it."
                    )
                }
            )
        with transaction.atomic():
            schedule_rows = WorkoutSchedule.objects.filter(owner=instance.owner, workout=instance)
            lock_schedule_rows(schedule_rows)
            get_object_or_404(WorkoutTemplate.objects.select_for_update(), pk=instance.pk)
            delete_schedule_rows(schedule_rows)
            # A task for this workout on a day it was never planned on, as
            # the calendar could write before every workout task had a day.
            PlannerEntry.objects.filter(
                owner=instance.owner, workout=instance, kind=PlannerEntry.Kind.TASK,
                parent__isnull=True, completed_at__isnull=True,
            ).delete()
            instance.delete()

    def get_queryset(self):
        # When each workout was last trained, worked out inside the page's own
        # query as a correlated subquery. Asked per workout instead, a saved
        # workouts list of fifty is fifty more queries; see
        # WorkoutTemplateSerializer.get_last_performed_at for what counts.
        #
        # Matched on the owner as well as the workout. Sessions can only name
        # the owner's own workouts, so this changes nothing today; it keeps
        # somebody else's training out of this date if that ever stops being
        # true.
        last_performed = (
            performed_sessions()
            .filter(workout=OuterRef("pk"), repbase_user=OuterRef("owner"))
            .values("performed_at")[:1]
        )
        return self.scope_to_owner(super().get_queryset()).annotate(
            last_performed_annotation=Subquery(last_performed)
        )

    def perform_create(self, serializer):
        serializer.save(owner=self.owner_profile())


class WorkoutExerciseViewSet(OwnedViewSetMixin, viewsets.ModelViewSet):
    queryset = WorkoutExercise.objects.select_related("workout", "exercise")
    serializer_class = WorkoutExerciseSerializer
    permission_classes = [IsAuthenticated]
    owner_lookup = "workout__owner"

    def get_queryset(self):
        return self.scope_to_owner(super().get_queryset())

    @transaction.atomic
    def perform_destroy(self, instance):
        get_object_or_404(WorkoutTemplate.objects.select_for_update(), pk=instance.workout_id)
        instance.delete()


@extend_schema_view(
    list=extend_schema(
        parameters=[
            OpenApiParameter(
                name="scheduled_date",
                type=OpenApiTypes.DATE,
                location=OpenApiParameter.QUERY,
                description="Return only workouts scheduled on this date.",
            ),
            OpenApiParameter(
                name="start",
                type=OpenApiTypes.DATE,
                location=OpenApiParameter.QUERY,
                description="Return only workouts scheduled on or after this date.",
            ),
            OpenApiParameter(
                name="end",
                type=OpenApiTypes.DATE,
                location=OpenApiParameter.QUERY,
                description="Return only workouts scheduled on or before this date.",
            ),
        ]
    )
)
class WorkoutScheduleViewSet(OwnedViewSetMixin, viewsets.ModelViewSet):
    """Workouts placed on days.

    `start` and `end` let a client draw one week without downloading every
    day it has ever scheduled, the way the planner and meals already do.
    """

    queryset = WorkoutSchedule.objects.select_related("owner", "workout")
    serializer_class = WorkoutScheduleSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        queryset = self.scope_to_owner(super().get_queryset())
        scheduled_date = date_param(self.request, "scheduled_date")
        start = date_param(self.request, "start")
        end = date_param(self.request, "end")
        if scheduled_date:
            queryset = queryset.filter(scheduled_date=scheduled_date)
        if start:
            queryset = queryset.filter(scheduled_date__gte=start)
        if end:
            queryset = queryset.filter(scheduled_date__lte=end)
        return queryset

    def perform_create(self, serializer):
        serializer.save(owner=self.owner_profile())

    def perform_destroy(self, instance):
        delete_schedule_rows(self.get_queryset().filter(pk=instance.pk))

    def perform_update(self, serializer):
        with transaction.atomic():
            lock_schedule_rows(self.get_queryset().filter(pk=serializer.instance.pk))
            previous = WorkoutSchedule.objects.select_related("workout").get(pk=serializer.instance.pk)
            serializer.instance = previous
            old_identity = (previous.workout_id, previous.scheduled_date)
            old_name = previous.workout.name
            saved = serializer.save()
            if old_identity == (saved.workout_id, saved.scheduled_date):
                return
            # The calendar's task is this day; it goes where the day went.
            move_schedule_tasks(saved, old_name)

    @extend_schema(
        request=PlanWeekSerializer,
        responses={200: WorkoutScheduleSerializer(many=True)},
        description=(
            "Fill a week in from the user's weekly repeats and return "
            "everything scheduled in it. Safe to call on every load: it only "
            "adds days a repeat still owes, and it refuses to plan a week that "
            "has already finished, since a past week records what was trained."
        ),
    )
    @action(
        detail=False,
        methods=["post"],
        url_path="plan-week",
        pagination_class=None,
    )
    def plan_week(self, request):
        serializer = PlanWeekSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        owner = self.owner_profile()
        week_start = week_start_for(serializer.validated_data["start"])
        plan_recurring_week(owner, week_start, today_for(owner))
        schedules = (
            WorkoutSchedule.objects.filter(
                owner=owner,
                scheduled_date__gte=week_start,
                scheduled_date__lt=week_start + timedelta(days=7),
            )
            .select_related("workout")
            .order_by("scheduled_date", "id")
        )
        return Response(WorkoutScheduleSerializer(schedules, many=True).data)

    @extend_schema(
        request=PlannerSyncSerializer,
        responses=PlannerEntrySerializer(many=True),
        description=(
            "Put a planner task on every scheduled day in the range that has "
            "not had one yet, and on every day from today on that has lost "
            "its task, and return the tasks that were created. Idempotent: a "
            "day whose task already exists is left alone, and deleting a "
            "workout's task removes the scheduled day as well."
        ),
    )
    @action(
        detail=False,
        methods=["post"],
        url_path="sync-planner",
        pagination_class=None,
    )
    def sync_planner(self, request):
        """Create the planner tasks a range of scheduled workouts still needs.

        The client used to do this: read the planner, work out which schedules
        had no task, and post one for each. It could not tell a day the user
        had cleared from a day never offered, so a deleted task came back on
        the next launch. Deleting a workout's task now removes its day too, so
        a day still ahead with no task is one to repair rather than one the
        user cleared; see `schedules_missing_tasks`.
        """
        serializer = PlannerSyncSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        owner = self.owner_profile()
        start = serializer.validated_data["start"]
        end = serializer.validated_data["end"]

        created = []
        with transaction.atomic():
            pending = list(schedules_missing_tasks(owner, start, end, today_for(owner)))
            # Read names after acquiring schedule locks. A joined template
            # would also be locked by SELECT FOR UPDATE and could invert a
            # rename's lock order; a pre-lock join could carry stale names.
            templates = {workout.pk: workout for workout in WorkoutTemplate.objects.filter(
                pk__in={schedule.workout_id for schedule in pending}
            ).only("id", "name")}
            for schedule in pending:
                # A task may already exist from before this endpoint, or from a
                # day the user made by hand. It is this workout on this day --
                # the database allows one -- so it is adopted and linked,
                # rather than colliding with the uniqueness rule or being left
                # behind when the day is removed.
                entry = PlannerEntry.objects.filter(
                    owner=owner,
                    workout_id=schedule.workout_id,
                    scheduled_date=schedule.scheduled_date,
                    kind=PlannerEntry.Kind.TASK,
                ).first()
                if entry is not None and entry.source_schedule_id is None:
                    PlannerEntry.objects.filter(pk=entry.pk).update(source_schedule=schedule)
                elif entry is None:
                    entry = PlannerEntry.objects.create(
                        owner=owner,
                        kind=PlannerEntry.Kind.TASK,
                        title=templates[schedule.workout_id].name,
                        category=PlannerCategory.WORKOUT,
                        scheduled_date=schedule.scheduled_date,
                        workout=templates[schedule.workout_id],
                        source_schedule=schedule,
                    )
                    created.append(entry)
                schedule.planner_synced_at = timezone.now()
                schedule.save(update_fields=["planner_synced_at", "updated_at"])

        return Response(PlannerEntrySerializer(created, many=True).data)


@extend_schema_view(
    list=extend_schema(
        parameters=[
            OpenApiParameter(
                name="start",
                type=OpenApiTypes.DATE,
                location=OpenApiParameter.QUERY,
                description="Return only meals on or after this date.",
            ),
            OpenApiParameter(
                name="end",
                type=OpenApiTypes.DATE,
                location=OpenApiParameter.QUERY,
                description="Return only meals on or before this date.",
            ),
        ]
    )
)
class FoodMealViewSet(OwnedViewSetMixin, viewsets.ModelViewSet):
    """Meals, with their foods nested on read.

    A day is drawn from one request rather than one per meal, which is why the
    entries come back inside the meal instead of behind another call.
    """

    queryset = FoodMeal.objects.prefetch_related("entries").select_related("owner")
    serializer_class = FoodMealSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        queryset = self.scope_to_owner(super().get_queryset())
        start = date_param(self.request, "start")
        end = date_param(self.request, "end")
        if start:
            queryset = queryset.filter(date__gte=start)
        if end:
            queryset = queryset.filter(date__lte=end)
        return queryset

    def perform_create(self, serializer):
        owner = self.owner_profile()
        # Numbered after whatever is already on that day, so a new meal lands
        # at the end rather than colliding with an existing position.
        date = serializer.validated_data.get("date")
        used = FoodMeal.objects.filter(owner=owner, date=date).count()
        serializer.save(owner=owner, position=used + 1)

    @extend_schema(responses={200: RecentFoodSerializer(many=True)})
    @action(detail=False, methods=["get"], url_path="recent-foods", pagination_class=None)
    def recent_foods(self, request):
        """Foods this person has logged before, most recent first.

        One row per distinct name: the picker offers a food to reuse, and the
        same yoghurt logged nine times is one choice, not nine.
        """
        entries = (
            FoodEntry.objects
            .filter(meal__owner=self.owner_profile())
            .order_by("-created_at")
        )
        seen = set()
        recent = []
        for entry in entries:
            key = entry.name.casefold()
            if key in seen:
                continue
            seen.add(key)
            recent.append(entry)
            # Stated rather than silent: the picker searches this list, so its
            # length is part of the contract.
            if len(recent) >= 100:
                break
        return Response(RecentFoodSerializer(recent, many=True).data)

    @extend_schema(
        request=EnsureFoodDaySerializer,
        responses={200: FoodMealSerializer(many=True)},
        description=(
            "Open a day and get its meals, creating the day's empty meal slots "
            "the first time. Safe to call every time a day is shown: it only "
            "adds slots a day is short of, so opening the same day twice does "
            "not double them."
        ),
    )
    @action(detail=False, methods=["post"], url_path="ensure-day", pagination_class=None)
    def ensure_day(self, request):
        """The meals on a day, with the empty ones a day starts with.

        A POST rather than something the day's GET does on the side: this
        writes rows, and a read that quietly created them would fill the
        database with days somebody scrolled past.

        The slots are laid down only on a day that has none. A day someone has
        already edited keeps exactly what they left on it - deleting a meal and
        coming back tomorrow must not quietly restore it, which is what topping
        every day up to four would do.
        """
        serializer = EnsureFoodDaySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        owner = self.owner_profile()
        date = serializer.validated_data["date"]
        meals = food_meals_for_day(owner, date)
        if not meals:
            meals = food_meals_for_day(owner, date, at_least=DEFAULT_FOOD_MEAL_COUNT)
        return Response(FoodMealSerializer(meals, many=True).data)

    @extend_schema(
        request=CopyFoodDaySerializer,
        responses={200: FoodMealSerializer(many=True)},
        description=(
            "Copy everything eaten on source_date onto target_date, meal names "
            "and all. Refused when the target day already has food on it, so "
            "sending the same request twice cannot quietly double a day. Foods "
            "are copied rather than linked: editing one afterwards leaves the "
            "day it came from alone."
        ),
    )
    @action(detail=False, methods=["post"], url_path="copy-day", pagination_class=None)
    def copy_day(self, request):
        """Repeat one day's eating on another, in one transaction.

        For the person who eats much the same thing daily and would otherwise
        retype it every morning.

        All of it or none of it. Half a day copied, with no way to see which
        half, is worse than a refusal the user can simply repeat.

        Empty meals on the source day are skipped rather than copied across as
        empty slots: what is being repeated is the eating, not the layout of
        the day it happened on.
        """
        body = CopyFoodDaySerializer(data=request.data)
        body.is_valid(raise_exception=True)

        owner = self.owner_profile()
        source = body.validated_data["source_date"]
        target = body.validated_data["target_date"]
        if source == target:
            raise ValidationError(
                {"target_date": "A day cannot be copied onto itself."}
            )

        source_meals = [
            meal
            for meal in FoodMeal.objects.filter(owner=owner, date=source)
            .prefetch_related("entries")
            .order_by("position", "id")
            if meal.entries.all()
        ]
        if not source_meals:
            raise ValidationError(
                {"source_date": "Nothing was logged on that day to copy."}
            )

        # Refused rather than merged. Appending to a day that already has food
        # would double it for anyone who tapped twice, and there is no way to
        # tell that apart from someone genuinely eating it all again.
        if FoodEntry.objects.filter(meal__owner=owner, meal__date=target).exists():
            raise ValidationError(
                {"target_date": "That day already has food logged on it."}
            )

        with transaction.atomic():
            meals = food_meals_for_day(owner, target, at_least=len(source_meals))
            filled = []
            entries = []
            for meal, source_meal in zip(meals, source_meals):
                # The name travels too: a meal called "Chicken bowl" yesterday
                # is the same meal today, and "Meal 2" would lose that.
                if meal.name != source_meal.name:
                    meal.name = source_meal.name
                    filled.append(meal)
                entries.extend(
                    FoodEntry(
                        meal=meal,
                        name=entry.name,
                        servings=entry.servings,
                        calories=entry.calories,
                        protein_grams=entry.protein_grams,
                        carbohydrate_grams=entry.carbohydrate_grams,
                        fat_grams=entry.fat_grams,
                        position=position,
                        **food_metadata_snapshot(entry),
                    )
                    for position, entry in enumerate(
                        source_meal.entries.all(), start=1
                    )
                )
            if filled:
                FoodMeal.objects.bulk_update(filled, ["name", "updated_at"])
            FoodEntry.objects.bulk_create(entries)

        copied = (
            FoodMeal.objects.filter(owner=owner, date=target)
            .prefetch_related("entries")
            .order_by("position", "id")
        )
        return Response(FoodMealSerializer(copied, many=True).data)


class FoodEntryViewSet(IdempotentCreateMixin, OwnedViewSetMixin, viewsets.ModelViewSet):
    """Foods inside meals. Ownership is the meal's owner, one step away."""

    queryset = FoodEntry.objects.select_related("meal", "meal__owner")
    serializer_class = FoodEntrySerializer
    permission_classes = [IsAuthenticated]
    owner_lookup = "meal__owner"

    def get_queryset(self):
        queryset = self.scope_to_owner(super().get_queryset())
        meal = id_param(self.request, "meal")
        return queryset.filter(meal_id=meal) if meal else queryset

    def perform_create(self, serializer):
        meal = serializer.validated_data["meal"]
        used = meal.entries.count()
        serializer.save(position=used + 1)


class NutritionGoalView(APIView):
    """The signed-in user's daily targets. A singleton, so no list or id."""

    permission_classes = [IsAuthenticated]

    def _goal(self, request):
        # Created on first read with the documented defaults, so the app never
        # has to handle "no goals yet" as a separate state.
        goal, _ = NutritionGoal.objects.get_or_create(
            owner=profile_for(request.user)
        )
        return goal

    @extend_schema(responses={200: NutritionGoalSerializer})
    def get(self, request):
        return Response(NutritionGoalSerializer(self._goal(request)).data)

    @extend_schema(request=NutritionGoalSerializer, responses={200: NutritionGoalSerializer})
    def patch(self, request):
        serializer = NutritionGoalSerializer(
            self._goal(request), data=request.data, partial=True
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)


@extend_schema_view(list=extend_schema(parameters=[OpenApiParameter(
    name="cookbook", type=int, location=OpenApiParameter.QUERY,
    description="Only recipes in this owned cookbook; omitted returns the owner's complete recipe library.")]))
class SavedFoodMealViewSet(IdempotentCreateMixin, OwnedViewSetMixin, viewsets.ModelViewSet):
    """Meals kept to reuse."""

    queryset = SavedFoodMeal.objects.prefetch_related("ingredients").select_related("owner")
    serializer_class = SavedFoodMealSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        queryset = self.scope_to_owner(super().get_queryset())
        cookbook_id = id_param(self.request, "cookbook")
        return queryset.filter(cookbook_id=cookbook_id) if cookbook_id else queryset

    def perform_create(self, serializer):
        serializer.save(owner=self.owner_profile())

    @transaction.atomic
    def perform_destroy(self, instance):
        from .cookbooks import lock_owner, touch
        lock_owner(self.owner_profile())
        cookbook_id = instance.cookbook_id
        instance.delete()
        touch([cookbook_id])

    @extend_schema(
        request=ApplySavedMealSerializer,
        responses={200: FoodMealSerializer(many=True)},
        description=(
            "Copy this saved meal's ingredients into the same numbered meal on "
            "each of several days, creating any meal that is not there yet. The "
            "ingredients are copied, not linked, so editing one afterwards does "
            "not change the recipe it came from, and deleting the recipe does "
            "not empty the days it was applied to."
        ),
    )
    @action(detail=True, methods=["post"], pagination_class=None)
    def apply(self, request, pk=None):
        """Copy a saved meal onto every day named, in one transaction.

        All the days or none of them. Half of a week's meal prep applied, with
        no way to tell which half, is worse than a refusal the user can repeat.

        Repeated dates are collapsed. The same day sent twice reads as a client
        retrying rather than as a request for two helpings, and the latter is
        what an unfiltered loop would silently produce.
        """
        saved = self.get_object()
        serializer = ApplySavedMealSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        owner = self.owner_profile()
        position = serializer.validated_data["position"]
        ingredients = list(saved.ingredients.all())
        dates = list(dict.fromkeys(serializer.validated_data["dates"]))

        touched = []
        with transaction.atomic():
            for date in dates:
                meal = food_meals_for_day(owner, date, at_least=position)[position - 1]
                used = meal.entries.count()
                FoodEntry.objects.bulk_create([
                    FoodEntry(
                        meal=meal,
                        name=ingredient.name,
                        servings=ingredient.servings,
                        calories=ingredient.calories,
                        protein_grams=ingredient.protein_grams,
                        carbohydrate_grams=ingredient.carbohydrate_grams,
                        fat_grams=ingredient.fat_grams,
                        position=used + offset + 1,
                        **food_metadata_snapshot(ingredient),
                    )
                    for offset, ingredient in enumerate(ingredients)
                ])
                touched.append(meal.pk)

        meals = (
            FoodMeal.objects.filter(pk__in=touched)
            .prefetch_related("entries")
            .order_by("date", "position", "id")
        )
        return Response(FoodMealSerializer(meals, many=True).data)


@extend_schema_view(
    list=extend_schema(
        parameters=[
            OpenApiParameter(
                name="search",
                type=str,
                location=OpenApiParameter.QUERY,
                description=(
                    "Match gyms whose name or city contains this, ignoring "
                    "case, punctuation and extra spaces."
                ),
            )
        ]
    )
)
@extend_schema_view(
    create=extend_schema(parameters=[MODERATION_CONSENT_PARAMETER]),
    update=extend_schema(parameters=[MODERATION_CONSENT_PARAMETER]),
    partial_update=extend_schema(parameters=[MODERATION_CONSENT_PARAMETER]),
)
class GymViewSet(viewsets.ModelViewSet):
    """Gyms, shared by everyone who trains at them.

    Not owned by anyone: a gym one user adds is exactly the gym the next user
    should be able to join, which is the whole point of the list. Anyone signed
    in may add one; nobody may edit or delete somebody else's.
    """

    queryset = Gym.objects.all()
    serializer_class = GymSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        # Not named member_count: that is a property on the model, and an
        # annotation of the same name is assigned onto the instance, which
        # a property without a setter refuses.
        queryset = super().get_queryset().annotate(members_here=Count("members"))
        search = self.request.query_params.get("search")
        if search:
            # Matched against the stored keys so "golds" finds "Gold\'s Gym".
            key = normalize_gym_text(search)
            if key:
                queryset = queryset.filter(
                    Q(normalized_name__contains=key) | Q(normalized_city__contains=key)
                )
        # Spelled out rather than left to Meta.ordering, which an aggregate
        # annotation discards: the Count above puts a GROUP BY on the query,
        # and Django then emits no ORDER BY at all. The list is paginated, so
        # without this the database is free to return rows in any order it
        # likes and a second page can repeat or skip what the first showed.
        # Ends on the primary key because name and city are not unique
        # together, and two gyms that tie need a decider that never does.
        return queryset.order_by("name", "city", "pk")

    def perform_create(self, serializer):
        serializer.save(created_by=profile_for(self.request.user))

    def _assert_owner(self, instance):
        # A gym nobody owns -- one the app shipped with, or one whose creator
        # has since deleted their account, which nulls the link -- is not open
        # to everyone. It used to be: anybody signed in could rename or delete
        # a gym other people list as theirs. Staff with permission to change
        # gyms can still correct one.
        owner = profile_for(self.request.user)
        if instance.created_by_id == owner.id:
            return
        if self.request.user.has_perm("core.change_gym"):
            return
        raise PermissionDenied("Only the person who added this gym can change it.")

    def perform_update(self, serializer):
        self._assert_owner(serializer.instance)
        serializer.save()

    def perform_destroy(self, instance):
        self._assert_owner(instance)
        if instance.members.exists():
            raise ValidationError(
                "People train here, so this gym cannot be removed."
            )
        instance.delete()

    @extend_schema(responses={200: PublicRepbaseUserSerializer(many=True)})
    @action(detail=True, methods=["get"], pagination_class=None)
    def members(self, request, pk=None):
        """Who trains here. This is what makes a shared gym worth having.

        Only the people whose profile the reader could open. A closed profile
        hides its gym, and listing the person here said where they train to
        any stranger who asked -- including somebody they had blocked, for
        whom that is the one thing worth knowing. The count on the gym still
        includes everybody; a number names nobody.
        """
        gym = self.get_object()
        viewer = profile_for(request.user)
        follows = Follow.objects.filter(follower=viewer, following=OuterRef("pk"))
        people = (
            without_blocked_authors(viewer, gym.members.select_related("user"), "pk")
            .filter(user__is_active=True)
            .filter(Q(pk=viewer.pk) | Q(is_profile_public=True) | Exists(follows))
            .order_by("user__username")
        )
        return Response(
            PublicRepbaseUserSerializer(
                people, many=True, context=self.get_serializer_context()
            ).data
        )


@extend_schema_view(
    list=extend_schema(
        parameters=[
            OpenApiParameter(
                name="start",
                type=OpenApiTypes.DATE,
                location=OpenApiParameter.QUERY,
                description="Return only entries on or after this date.",
            ),
            OpenApiParameter(
                name="end",
                type=OpenApiTypes.DATE,
                location=OpenApiParameter.QUERY,
                description="Return only entries on or before this date.",
            ),
            OpenApiParameter(
                name="category",
                type=str,
                location=OpenApiParameter.QUERY,
                enum=[choice[0] for choice in PlannerCategory.choices],
                description="Return only entries in this category.",
            ),
            OpenApiParameter(
                name="kind",
                type=str,
                location=OpenApiParameter.QUERY,
                enum=[choice[0] for choice in PlannerEntry.Kind.choices],
                description="Return only tasks, or only events.",
            ),
            OpenApiParameter(
                name="is_complete",
                type=bool,
                location=OpenApiParameter.QUERY,
                description=(
                    "Return only finished tasks, or only unfinished ones. "
                    "Events are never complete, so this excludes them when "
                    "true."
                ),
            ),
            OpenApiParameter(
                name="parent",
                type=int,
                location=OpenApiParameter.QUERY,
                description=(
                    "Return the steps of this task. Omitted, the list carries "
                    "headings only: a step is drawn under its parent, and one "
                    "listed beside it would be counted twice."
                ),
            ),
            OpenApiParameter(
                name="include_subtasks",
                type=bool,
                location=OpenApiParameter.QUERY,
                description="Include steps as rows of the list in their own right.",
            ),
        ]
    ),
    update=extend_schema(
        parameters=[OpenApiParameter(
            name="scope", type=str, location=OpenApiParameter.QUERY,
            enum=["occurrence", "following"], default="occurrence",
            description="Occurrence edits one entry. Following splits its repeat from this original occurrence onward; earlier and completed occurrences are unchanged.",
        )],
    ),
    partial_update=extend_schema(
        parameters=[OpenApiParameter(
            name="scope", type=str, location=OpenApiParameter.QUERY,
            enum=["occurrence", "following"], default="occurrence",
            description="Occurrence edits one entry. Following may change repeat_every_days, repeat_on_weekdays or repeat_ends_on for this and future unfinished occurrences. Read access to a shared calendar never permits editing.",
        )],
    ),
    destroy=extend_schema(
        parameters=[
            OpenApiParameter(
                name="scope",
                type=str,
                location=OpenApiParameter.QUERY,
                enum=["occurrence", "following"],
                default="occurrence",
                description=(
                    "Following ends this repeat from the addressed original "
                    "occurrence and removes unfinished future projections, "
                    "preserving completed history and earlier dates. A "
                    "completed occurrence cannot use following scope. "
                    "Occurrence (the default) deletes only the addressed entry."
                ),
            ),
        ]
    ),
)
class PlannerEntryViewSet(IdempotentCreateMixin, OwnedViewSetMixin, viewsets.ModelViewSet):
    """Tasks and events on the planner.

    The date range is a filter rather than a required window so the same
    endpoint draws a month of calendar marks, a week strip, and one day's list.
    """

    # Steps come with their parent. Without the prefetch a day of ten tasks
    # is eleven queries, and the serializer reads `subtasks` three times per
    # row -- for the array and for both counts -- so the prefetched cache is
    # what keeps that one query rather than thirty.
    queryset = PlannerEntry.objects.select_related("owner", "workout", "recurrence").prefetch_related(
        "subtasks"
    )
    serializer_class = PlannerEntrySerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        queryset = self.scope_to_owner(super().get_queryset())
        start = date_param(self.request, "start")
        end = date_param(self.request, "end")
        category = self.request.query_params.get("category")
        kind = self.request.query_params.get("kind")
        is_complete = self.request.query_params.get("is_complete")

        # Repeating tasks are written out as the calendar reaches them, rather
        # than years ahead on the day the rule was made. On the list only:
        # every screen that draws days asks for a range, and a detail route
        # naming one row has no range to fill.
        if self.action == "list" and end:
            materialize_planner_repeats(self.owner_profile(), end)

        # A step is drawn under its parent, not as a row of the day. Listing
        # both would show the same work twice and make "3 of 5 done" count the
        # heading as a sixth thing. `parent` asks for one task's steps;
        # `include_subtasks` is the escape hatch for anything wanting the lot.
        #
        # On the list only. `get_queryset` is what detail routes look a row up
        # in, so hiding steps here hid them from retrieve, patch and delete
        # too -- a step could be created and then never ticked off, because
        # every request naming it answered 404.
        if self.action == "list":
            parent = id_param(self.request, "parent")
            if parent:
                queryset = queryset.filter(parent_id=parent)
            elif self.request.query_params.get("include_subtasks") != "true":
                queryset = queryset.filter(parent__isnull=True)
        if start:
            queryset = queryset.filter(scheduled_date__gte=start)
        if end:
            queryset = queryset.filter(scheduled_date__lte=end)
        if category:
            queryset = queryset.filter(category=category)
        if kind:
            queryset = queryset.filter(kind=kind)
        if is_complete is not None:
            # Completion is stored as the time it happened, so "finished" is
            # simply having one.
            wants_complete = is_complete.lower() in ("true", "1")
            queryset = queryset.filter(completed_at__isnull=not wants_complete)
        return queryset

    @transaction.atomic
    def perform_create(self, serializer):
        owner = self.owner_profile()
        type(owner).objects.select_for_update().get(pk=owner.pk)
        serializer.validated_data.update(serializer.validate(dict(serializer.validated_data)))
        if self.request.query_params.get("scope", "occurrence") != "occurrence":
            raise ValidationError({"scope": "Create an entry before editing a series."})
        # Write-only, so they are not fields of the row being saved.
        interval = serializer.validated_data.pop("repeat_every_days", None)
        weekdays = serializer.validated_data.pop("repeat_on_weekdays", None)
        ends_on = serializer.validated_data.pop("repeat_ends_on", None)
        workout = serializer.validated_data.get("workout")
        lock_workout_days(owner, [(workout and workout.pk, serializer.validated_data.get("scheduled_date"))])
        entry = serializer.save(owner=owner)
        # A workout put on the calendar is a workout planned for that day, so
        # Training and Home show it too.
        plan_workout_task(entry)

        if interval is not None or weekdays is not None:
            rule = PlannerRecurrence.objects.create(
                owner=owner,
                interval_days=interval or 1,
                weekdays=weekdays or [],
                starts_on=entry.scheduled_date,
                ends_on=ends_on,
                title=entry.title,
                category=entry.category,
                priority=entry.priority,
                scheduled_time=entry.scheduled_time,
                duration_minutes=entry.duration_minutes,
                notes=entry.notes,
                kind=entry.kind,
                color=entry.color,
                scheduling_timezone=entry.scheduling_timezone,
                workout=entry.workout,
            )
            # The day the person actually filled in belongs to the rule too,
            # and is already written -- so it is claimed rather than written
            # again, and the rule starts counting from the day after.
            entry.recurrence = rule
            entry.recurrence_date = entry.scheduled_date
            entry.save(update_fields=["recurrence", "recurrence_date", "updated_at"])
            rule.materialized_through = entry.scheduled_date
            rule.save(update_fields=["materialized_through", "updated_at"])
            materialize_planner_repeats(
                owner, entry.scheduled_date + timedelta(days=PLANNER_REPEAT_HORIZON_DAYS)
            )

        # A new step lands unfinished, so a parent that had been ticked off
        # is no longer done. Asked rather than assumed, because the parent may
        # have had no steps at all until this one.
        sync_parent_completion(entry.parent)
        # A step added to a repeating day teaches the rule, so every later day
        # starts with it too.
        self._adopt_steps_into_rule(entry)

    def _adopt_steps_into_rule(self, step):
        """Teach the repeat the steps its first day was given.

        Steps arrive after the task -- each one carries the task's id, which
        does not exist until the task is saved -- so a rule cannot learn them
        at the moment it is made. It learns them the first time a step lands on
        a day it wrote.

        Days still to come are given the steps too. Days already gone are left
        alone: they are a record of what was planned then, and rewriting them
        would add work to a day somebody has already finished with.
        """
        parent = step.parent
        if parent is None or parent.recurrence_id is None:
            return
        rule = parent.recurrence

        titles = list(parent.subtasks.order_by("id").values_list("title", flat=True))
        rule.steps.all().delete()
        PlannerRecurrenceStep.objects.bulk_create(
            [
                PlannerRecurrenceStep(recurrence=rule, title=title, position=at)
                for at, title in enumerate(titles)
            ]
        )

        # The rule had already written days ahead before it knew about any of
        # this, and `materialize_planner_repeats` will not revisit them --
        # which is what keeps a deleted day deleted. So the ones after this one
        # are filled in here instead, and only where they are still empty.
        ahead = PlannerEntry.objects.filter(
            owner=parent.owner,
            recurrence=rule,
            parent__isnull=True,
            scheduled_date__gt=parent.scheduled_date,
            completed_at__isnull=True,
        ).prefetch_related("subtasks")
        for day_task in ahead:
            # Only what the day is missing. Skipping any day that already had
            # a step meant the second step added never travelled: the first one
            # had made every day ahead non-empty. Adding rather than replacing
            # also leaves a step somebody deleted from one day deleted, which
            # is the behaviour that day's own edit asked for.
            present = {step.title for step in day_task.subtasks.all()}
            missing = [title for title in titles if title not in present]
            if not missing:
                continue
            PlannerEntry.objects.bulk_create(
                [
                    PlannerEntry(
                        owner=parent.owner,
                        kind=PlannerEntry.Kind.TASK,
                        title=title,
                        category=day_task.category,
                        scheduled_date=day_task.scheduled_date,
                        parent=day_task,
                        is_subtask=True,
                    )
                    for title in missing
                ]
            )

    @transaction.atomic
    def perform_update(self, serializer):
        owner = self.owner_profile()
        type(owner).objects.select_for_update().get(pk=owner.pk)
        instance = serializer.instance
        data = serializer.validated_data
        workout = data["workout"] if "workout" in data else instance.workout
        day = data.get("scheduled_date", instance.scheduled_date)
        # Schedules before tasks, as every schedule write takes them.
        lock_workout_days(
            owner,
            [(instance.workout_id, instance.scheduled_date), (workout and workout.pk, day)],
            schedule_id=instance.source_schedule_id,
        )
        # Lock only the entry: recurrence is nullable, and PostgreSQL refuses
        # FOR UPDATE on that outer-joined side. The rule is locked separately.
        # The owner filter is deliberately repeated under the lock. A shared
        # calendar grants read access; it never enters this mutation route.
        serializer.instance = get_object_or_404(
            self.scope_to_owner(PlannerEntry.objects.select_for_update(of=("self",))).select_related("recurrence"),
            pk=serializer.instance.pk,
        )
        # Re-read under the lock: its day may have moved or gone meanwhile
        # (a 404 above when the task went with its removed day).
        previous_id = schedule_id_for(serializer.instance)
        serializer.validated_data.update(serializer.validate(dict(serializer.validated_data)))
        if self.request.query_params.get("scope") == "following":
            serializer.instance = self._update_following(serializer)
        else:
            entry = serializer.save()
            # Moving a workout on the calendar, or choosing another, changes
            # the plan Training and Home read; see `plan_workout_task`.
            plan_workout_task(entry, previous_id)
            sync_parent_completion(entry.parent)

    def _update_following(self, serializer):
        """Split a rule, not its history, keeping each occurrence's identity.

        Unmentioned occurrence-specific changes survive a metadata edit. An
        explicit date/weekday/interval change rebuilds future dates, but never
        changes the original occurrence date used for sharing boundaries and
        privacy exceptions. Completed rows stay on their original rule.
        """
        entry = serializer.instance
        owner = entry.owner
        rule = get_object_or_404(
            PlannerRecurrence.objects.select_for_update(), pk=entry.recurrence_id, owner=owner,
        )
        identity = entry.recurrence_date or entry.scheduled_date
        boundary = identity - timedelta(days=rule.identity_offset_days)
        if boundary < today_for(owner):
            raise ValidationError({"scope": "Edit a past occurrence on its own; following starts today or later."})
        if not rule.covers(boundary):
            raise ValidationError({"scope": "This occurrence no longer belongs to an active stretch of the repeat."})
        changes = dict(serializer.validated_data)
        changes.pop("is_complete", None)  # False is a harmless legacy form value, not a series action.
        if not serializer.partial:
            for field in serializer.SCHEDULE_FIELDS_CLEARED_BY_PUT:
                changes.setdefault(field, None)
        interval = changes.pop("repeat_every_days", None)
        weekdays = changes.pop("repeat_on_weekdays", None)
        ends = changes.pop("repeat_ends_on", rule.ends_on)
        calendar_changed = "scheduled_date" in changes or interval is not None or weekdays is not None
        first_day = changes.pop("scheduled_date", boundary)
        fields = (
            "kind", "title", "category", "priority", "scheduled_time", "duration_minutes",
            "notes", "color", "scheduling_timezone", "workout",
        )
        template = {name: changes.get(name, getattr(rule, name)) for name in fields}
        self._validate_repeat_projection(template)
        future = list(PlannerEntry.objects.select_for_update().filter(
            owner=owner, recurrence=rule, parent__isnull=True,
        ).filter(
            Q(recurrence_date__gte=identity)
            | Q(recurrence_date__isnull=True, scheduled_date__gte=boundary)
        ).prefetch_related("subtasks"))
        if template["kind"] == PlannerEntry.Kind.EVENT and any(
            row.completed_at is None and row.subtasks.all() for row in future
        ):
            raise ValidationError({"kind": "Remove the task steps before changing a series to events."})
        next_rule = PlannerRecurrence(
            owner=owner, series_id=rule.series_id, starts_on=first_day, ends_on=ends,
            interval_days=interval if interval is not None else (1 if weekdays is not None else rule.interval_days),
            weekdays=weekdays if weekdays is not None else ([] if interval is not None else rule.weekdays),
            identity_offset_days=(identity - first_day).days,
            **template,
        )
        horizon = min(
            max(rule.materialized_through or boundary, first_day + timedelta(days=PLANNER_REPEAT_HORIZON_DAYS)),
            plan_ahead_limit(owner),
        )
        desired = {
            day + timedelta(days=next_rule.identity_offset_days): day
            for day in next_rule.days_through(horizon)
        }
        existing = {(row.recurrence_date or row.scheduled_date): row for row in future}
        updates, deletions, creations = [], [], []
        for occurrence_identity, row in existing.items():
            if row.completed_at is not None:
                continue
            if occurrence_identity not in desired:
                deletions.append(row.pk)
                continue
            for name in fields:
                if name in changes:
                    setattr(row, name, changes[name])
            if calendar_changed:
                row.scheduled_date = desired[occurrence_identity]
            row.recurrence_date = occurrence_identity
            self._validate_repeat_projection({name: getattr(row, name) for name in fields})
            updates.append(row)
        for occurrence_identity, day in desired.items():
            if occurrence_identity in existing:
                continue
            old_day = occurrence_identity - timedelta(days=rule.identity_offset_days)
            if (
                rule.materialized_through is not None and old_day <= rule.materialized_through
                and rule.covers(old_day)
            ):
                # A deliberately deleted occurrence stays deleted when merely
                # renaming or recoloring its series.
                continue
            creations.append(PlannerEntry(
                owner=owner, scheduled_date=day, recurrence_date=occurrence_identity, **template,
            ))

        # Check the final state before changing anything. In particular, a
        # workout repeat cannot steal a separately created workout/day row.
        affected_ids = deletions + [row.pk for row in updates]
        targets = set()
        for row in updates + creations:
            if row.kind != PlannerEntry.Kind.TASK or not row.workout_id:
                continue
            key = (row.workout_id, row.scheduled_date)
            if key in targets:
                raise ValidationError({"workout": "A workout is already planned on one of the resulting dates."})
            targets.add(key)
        if targets:
            clashes = PlannerEntry.objects.filter(
                owner=owner, kind=PlannerEntry.Kind.TASK,
                workout_id__in={target[0] for target in targets},
                scheduled_date__in={target[1] for target in targets},
            ).exclude(pk__in=affected_ids).values_list("workout_id", "scheduled_date")
            if targets.intersection(clashes):
                raise ValidationError({"workout": "A workout is already planned on one of the resulting dates."})
        next_rule.save()
        step_titles = rule.step_titles() if next_rule.kind == PlannerEntry.Kind.TASK else []
        PlannerRecurrenceStep.objects.bulk_create([
            PlannerRecurrenceStep(recurrence=next_rule, title=title, position=at)
            for at, title in enumerate(step_titles)
        ])
        rule.ends_on = boundary
        rule.save(update_fields=["ends_on", "updated_at"])
        PlannerEntry.objects.filter(owner=owner, pk__in=deletions).delete()
        # Temporarily remove workout links inside this transaction so shifting
        # a sequence of task dates does not collide with its own previous day.
        PlannerEntry.objects.filter(owner=owner, pk__in=[row.pk for row in updates]).update(workout=None)
        now = timezone.now()
        for row in updates:
            row.recurrence = next_rule
            row.updated_at = now
        PlannerEntry.objects.bulk_update(
            updates, [*fields, "recurrence", "recurrence_date", "scheduled_date", "updated_at"],
        )
        if calendar_changed and updates:
            PlannerEntry.objects.filter(parent_id__in=[row.pk for row in updates]).update(
                scheduled_date=Case(*[
                    When(parent_id=row.pk, then=Value(row.scheduled_date)) for row in updates
                ], output_field=models.DateField()),
                updated_at=now,
            )
        for row in creations:
            row.recurrence = next_rule
        PlannerEntry.objects.bulk_create(creations)
        if step_titles:
            PlannerEntry.objects.bulk_create([
                PlannerEntry(
                    owner=owner, kind=PlannerEntry.Kind.TASK, title=title,
                    category=row.category, scheduled_date=row.scheduled_date,
                    parent=row, is_subtask=True,
                ) for row in creations for title in step_titles
            ])
        next_rule.materialized_through = horizon
        next_rule.save(update_fields=["materialized_through", "updated_at"])
        entry.refresh_from_db()
        return entry

    @staticmethod
    def _validate_repeat_projection(values):
        # Validation against just the addressed occurrence is not enough:
        # that occurrence may have different overrides from the rule or from
        # another future row. Reject every resulting invalid pair before any
        # bulk update, rather than relying on a constraint to turn it into 500.
        if values["duration_minutes"] is not None and values["scheduled_time"] is None:
            raise ValidationError({"duration_minutes": "Include a start time or remove the duration for the resulting series."})
        categories = EVENT_CATEGORIES if values["kind"] == PlannerEntry.Kind.EVENT else TASK_CATEGORIES
        if values["category"] not in categories:
            raise ValidationError({"category": "Choose a category matching every resulting entry's kind."})

    @transaction.atomic
    def perform_destroy(self, instance):
        # Owner, then schedules, then tasks: the order create and update take.
        owner = self.owner_profile()
        type(owner).objects.select_for_update().get(pk=owner.pk)
        lock_workout_days(
            owner,
            [(instance.workout_id, instance.scheduled_date)],
            schedule_id=instance.source_schedule_id,
        )
        self._destroy(instance)

    def _destroy(self, instance):
        # `?scope=following` ends the repeat from this day on; anything else
        # removes this day alone. Default is the narrow one on purpose: a
        # delete that quietly took a year of tasks with it would be the worst
        # kind of surprise, so the wider act has to be asked for.
        owner = self.owner_profile()
        type(owner).objects.select_for_update().get(pk=owner.pk)
        scope = self.request.query_params.get("scope", "occurrence")
        if scope not in ("occurrence", "following"):
            raise ValidationError({"scope": "Use occurrence or following."})
        instance = get_object_or_404(
            self.scope_to_owner(PlannerEntry.objects.select_for_update(of=("self",))).select_related("recurrence"), pk=instance.pk,
        )
        following = scope == "following"
        if following and (instance.recurrence_id is None or instance.parent_id is not None):
            raise ValidationError({"scope": "Following requires a repeating top-level entry."})
        if following and instance.completed_at is not None:
            raise ValidationError({"scope": "Delete a completed occurrence on its own, not with following scope."})
        rule = instance.recurrence if following else None
        # Removing a workout from the calendar removes it from the day, so
        # Training and Home stop showing it as well.
        unplan_workout_task(instance)

        # Held before the row goes: afterwards `instance.parent` still answers
        # from the in-memory object, but reading it after the delete is the
        # kind of thing that quietly stops working.
        parent = instance.parent
        identity = instance.recurrence_date or instance.scheduled_date
        day = identity - timedelta(days=rule.identity_offset_days) if rule else instance.scheduled_date
        if following and day < today_for(owner):
            raise ValidationError({"scope": "Delete a past occurrence on its own; following starts today or later."})
        super().perform_destroy(instance)

        if rule is not None:
            # Everything it wrote from here on was a plan, not a record, so it
            # goes. Days already ticked off are left alone: ending a habit is
            # not the same as saying it never happened.
            PlannerEntry.objects.filter(
                owner=instance.owner,
                recurrence=rule,
                recurrence_date__gte=identity,
                completed_at__isnull=True,
            ).delete()

            # Closed even at its first occurrence, so surviving history keeps
            # the original rule/series identity and never loses its privacy key.
            rule.ends_on = min(day, rule.ends_on) if rule.ends_on else day
            rule.save(update_fields=["ends_on", "updated_at"])
        # Deleting the last outstanding step can finish the parent, and
        # deleting every step hands the checkbox back to the parent itself --
        # `sync_parent_completion` leaves a childless task alone, so what it
        # was before the steps existed is what it keeps.
        sync_parent_completion(parent)


class WorkoutRecurrenceViewSet(
    OwnedViewSetMixin,
    mixins.CreateModelMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    """Workouts that repeat weekly.

    There is deliberately no update endpoint. Changing a repeat means ending
    the rule in force at this week and starting a new one, which is delete
    followed by create; expressing it that way keeps finished weeks resolving
    through the plan that was actually in place then.

    Listing returns only rules still in force. A closed rule is history: it
    explains what a past week held, and no screen lists it.
    """

    queryset = WorkoutRecurrence.objects.select_related("owner", "workout")
    serializer_class = WorkoutRecurrenceSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return self.scope_to_owner(super().get_queryset()).filter(
            effective_until__isnull=True
        )

    def perform_create(self, serializer):
        owner = self.owner_profile()
        today = today_for(owner)
        recurrence = serializer.save(
            owner=owner,
            effective_from=week_start_for(today),
        )
        # Claim the current week straight away. The workout is already on the
        # calendar for the day the user turned this on, so nothing new appears
        # now; it stops the rule re-adding it if they remove it this week.
        plan_recurring_week(recurrence.owner, week_start_for(today), today)

    def perform_destroy(self, instance):
        current_week = week_start_for(today_for(instance.owner))
        # Clear only the weeks this rule had run ahead and planned. The current
        # week is left exactly as it is: those days are on the calendar in
        # front of the user, and one of them may already have been trained.
        # Days the user put there by hand are untouched, which is what the
        # source_recurrence link is for.
        delete_schedule_rows(WorkoutSchedule.objects.filter(
            source_recurrence=instance,
            scheduled_date__gte=current_week + timedelta(days=7),
        ))
        if instance.materialized_through is None:
            # Never reached a calendar, so no week depends on it.
            instance.delete()
        else:
            instance.effective_until = current_week
            instance.save(update_fields=["effective_until", "updated_at"])


#: GPS fixes one session may hold: about fourteen hours at one a second. The
#: app uploads a whole track in one request, which is capped at 20,000.
MAX_ROUTE_POINTS_PER_SESSION = 50_000


@extend_schema_view(
    list=extend_schema(
        parameters=[
            OpenApiParameter(
                name="since",
                type=OpenApiTypes.DATE,
                location=OpenApiParameter.QUERY,
                description=(
                    "Only sessions on or after this date, so a client can ask "
                    "for a week without paging its whole history."
                ),
            ),
            OpenApiParameter(
                name="status",
                type=str,
                location=OpenApiParameter.QUERY,
                enum=[choice[0] for choice in WorkoutSession.Status.choices],
                description="Return only sessions in this state.",
            ),
            OpenApiParameter(
                name="workout",
                type=int,
                location=OpenApiParameter.QUERY,
                description="Return only sessions for this workout template.",
            ),
            OpenApiParameter(
                name="workout_name",
                type=str,
                location=OpenApiParameter.QUERY,
                description=(
                    "Return only sessions whose workout has this name, "
                    "matched without regard to case. Groups a workout's "
                    "history by what it is called rather than by record."
                ),
            ),
            OpenApiParameter(
                name="activity",
                type=str,
                location=OpenApiParameter.QUERY,
                description=(
                    "Return only sessions whose workout is this activity "
                    "(`tennis`, `running`, ...). A slug the server does not "
                    "know matches nothing."
                ),
            ),
        ]
    )
)
class WorkoutSessionViewSet(IdempotentCreateMixin, OwnedViewSetMixin, viewsets.ModelViewSet):
    queryset = (
        WorkoutSession.objects.select_related("repbase_user", "workout", "health_summary")
        # No prefetch of route_points. Serialising a session reads its track
        # values from route_summary, so the points are not touched -- and
        # prefetching them meant a page of fifty sessions pulled every GPS fix
        # of every one of them into memory to produce eight numbers. The
        # points have their own endpoint for the one screen that draws them.

        # Counted in the same query rather than per session. A history of a
        # hundred sessions would otherwise be a hundred extra counts.
        .annotate(
            logged_set_total=Count(
                "session_exercises__sets",
                filter=Q(session_exercises__sets__weight_kg__isnull=False)
                | Q(session_exercises__sets__reps__isnull=False),
                distinct=True,
            )
        )
    )
    serializer_class = WorkoutSessionSerializer
    permission_classes = [IsAuthenticated]
    owner_lookup = "repbase_user"

    @property
    def throttle_scope(self):
        # Uploading a route writes up to 20,000 rows, so it has a limit of its
        # own. Reading one does not: session history opens routes freely.
        if self.action == "route" and self.request.method == "POST":
            return "route"
        return None

    def perform_destroy(self, instance):
        """Throwing the session away un-ticks the task it ticked.

        The mirror of `end`, and the half that was missing. Undo on a
        finished day deletes its sessions, so without this the training
        vanished from Training while the calendar went on showing the day
        as done -- the same two-screens-disagreeing problem as before, just
        pointing the other way.

        Nothing is unticked while any finished session still accounts for
        the day. Undo deletes them one at a time, and a day trained twice
        must not come unticked by the first of the two going.

        A task the person ticked by hand on a day that also holds a session
        is unticked with it. There is nothing recorded to tell the two
        apart, and "no session for this day" is the better reading.
        """
        day = training_day_of(instance)
        tasks = (
            planner_tasks_for(instance)
            if instance.status == WorkoutSession.Status.COMPLETED
            else PlannerEntry.objects.none()
        )
        owner_id = instance.repbase_user_id
        workout_id = instance.workout_id
        instance.delete()

        if day is None or not workout_id:
            return
        # A day either side in UTC, rather than scanning every session ever
        # recorded. No zone is offset far enough for a local day's training
        # to have started outside that window, and the exact comparison is
        # done per session below anyway.
        others = WorkoutSession.objects.filter(
            repbase_user_id=owner_id,
            workout_id=workout_id,
            status=WorkoutSession.Status.COMPLETED,
            started_at__date__gte=day - timedelta(days=1),
            started_at__date__lte=day + timedelta(days=1),
        ).select_related("repbase_user")
        if any(training_day_of(other) == day for other in others):
            return
        tasks.filter(completed_at__isnull=False).update(
            completed_at=None, updated_at=timezone.now()
        )

    def get_queryset(self):
        queryset = self.scope_to_owner(super().get_queryset())

        # Bounded reads. Without this the only way to ask for the
        # sessions of one week was to page every session ever
        # recorded, which is what the dashboard used to do.
        # date_param, not parse_date: parse_date raises ValueError on a
        # well-formed date that does not exist, so ?since=2026-02-30 was a 500.
        since = date_param(self.request, "since")
        if since:
            queryset = queryset.filter(
                Q(ended_at__date__gte=since)
                | Q(ended_at__isnull=True, started_at__date__gte=since)
            )
        session_status = self.request.query_params.get("status")
        workout = id_param(self.request, "workout")
        workout_name = self.request.query_params.get("workout_name")
        if session_status:
            queryset = queryset.filter(status=session_status)
        if workout:
            queryset = queryset.filter(workout_id=workout)
        if workout_name:
            queryset = queryset.filter(workout__name__iexact=workout_name)
        activity = (self.request.query_params.get("activity") or "").strip()
        if activity:
            queryset = queryset.filter(workout__activity=activity)
        # Same reason as the gym list: the logged_set_total annotation groups
        # the query, which drops Meta.ordering and leaves history unordered
        # while it is being paged. created_at is auto_now_add, so sessions
        # written in the same instant -- an import, or a test -- share one,
        # and the key breaks the tie in the same direction as the date.
        return queryset.order_by("-created_at", "-pk")

    def perform_update(self, serializer):
        """Apply a PATCH to the session as it is now, not as it was read.

        The row is read again under a lock, so a route upload or Health
        import committing at the same moment is either wholly before this
        write or wholly after it. That matters for a typed-in distance, whose
        copy into recorded_distance_km depends on whether the session has a
        measured one -- which the upload may have just given it.
        """
        with transaction.atomic():
            serializer.instance = get_object_or_404(
                self.scope_to_owner(WorkoutSession.objects.select_for_update()),
                pk=serializer.instance.pk,
            )
            serializer.save()

    @transaction.atomic
    def perform_create(self, serializer):
        workout = serializer.validated_data.get("workout")
        if workout is not None:
            # Lock only the template row (no nullable joins under PostgreSQL),
            # shared with every relation mutation and atomic plan replacement.
            get_object_or_404(WorkoutTemplate.objects.select_for_update(), pk=workout.pk)
        session = serializer.save(repbase_user=self.owner_profile())
        if session.workout_id:
            planned = list(session.workout.workout_exercises.select_related("exercise"))
            if any(item.target_sets > 50 for item in planned):
                raise ValidationError({"workout": "Reduce each exercise to at most 50 planned sets before starting."})
            SessionExercise.objects.bulk_create(
                [
                    SessionExercise(
                        session=session,
                        exercise=item.exercise,
                        order=item.order,
                        notes=item.notes,
                        workout_exercise_id=item.pk,
                        planned_sets=item.snapshot_planned_sets(),
                        rest_seconds=item.rest_seconds,
                        superset_group=item.superset_group,
                    )
                    for item in planned
                ]
            )

    @extend_schema(request=None, responses=WorkoutSessionSerializer)
    @action(detail=True, methods=["post"])
    def start(self, request, pk=None):
        with transaction.atomic():
            session = get_object_or_404(
                self.scope_to_owner(WorkoutSession.objects.select_for_update()),
                pk=pk,
            )
            # A lost response must not turn a successful start into a 409 on
            # retry, or move the clock. The phone that sent this cannot tell a
            # reply that never arrived from one that never happened, so it
            # sends it again -- and the session it is asking about is the one
            # it already started. Replaying what is there answers the question
            # it is actually asking. Same shape as finish, deliberately.
            if session.status == WorkoutSession.Status.ACTIVE:
                return Response(self.get_serializer(session).data)
            if session.status != WorkoutSession.Status.PLANNED:
                return Response(
                    {"detail": "Only a planned session can be started."},
                    status=status.HTTP_409_CONFLICT,
                )
            session.status = WorkoutSession.Status.ACTIVE
            session.started_at = timezone.now()
            session.save(update_fields=["status", "started_at", "updated_at"])
        return Response(self.get_serializer(session).data)

    @extend_schema(request=SessionFinishSerializer, responses=WorkoutSessionSerializer)
    @action(detail=True, methods=["post"])
    def end(self, request, pk=None):
        with transaction.atomic():
            session = get_object_or_404(
                self.scope_to_owner(WorkoutSession.objects.select_for_update()),
                pk=pk,
            )
            # A lost response must not turn a successful finish into a 409 on
            # retry, or change its original completion time.
            if session.status == WorkoutSession.Status.COMPLETED:
                return Response(self.get_serializer(session).data)
            payload = SessionFinishSerializer(data=request.data)
            payload.is_valid(raise_exception=True)
            ended_at = payload.validated_data.get("ended_at", timezone.now())
            if session.started_at and ended_at < session.started_at:
                raise ValidationError({"ended_at": "Finish time must not precede the session start."})
            if session.status != WorkoutSession.Status.ACTIVE:
                return Response(
                    {"detail": "Only an active session can be ended."},
                    status=status.HTTP_409_CONFLICT,
                )
            session.status = WorkoutSession.Status.COMPLETED
            session.ended_at = ended_at
            session.full_clean()
            session.save(update_fields=["status", "ended_at", "updated_at"])

            # A finished workout ticks its own task off.
            #
            # The planner entry and the session are two records of one
            # intention, and only the session knew it had happened. The
            # calendar went on showing "Push Day" unticked and the day as
            # "0/2" after the training was done, which reads as not having
            # trained -- and the one number a planner exists to get right is
            # what is still outstanding.
            #
            # Done here rather than in the app because the link is the
            # server's: the website reads the same rows and would otherwise
            # disagree with the phone about the same day.
            #
            # Which task that is, and why that day, is `planner_tasks_for`.
            #
            # Only an untouched task is claimed, so a retry cannot overwrite
            # the time an earlier finish recorded, and `updated_at` is set by
            # hand because `.update()` does not run `auto_now`.
            planner_tasks_for(session).filter(completed_at__isnull=True).update(
                completed_at=ended_at, updated_at=timezone.now()
            )
        return Response(self.get_serializer(session).data)

    @extend_schema(
        request=ActivityLogSerializer,
        responses={201: WorkoutSessionSerializer},
        parameters=[IDEMPOTENCY_KEY_PARAMETER],
        description=(
            "Log a finished session after the fact: an activity, when it "
            "started and how long it lasted, with optional effort, calories, "
            "distance, details and notes. Creates a completed session marked "
            "`is_manual_entry`, ending `duration_seconds` after `started_at` "
            "(at most five minutes from now). The workout is `workout` (one of "
            "yours, of this activity) or the one named `workout_name`, ignoring "
            "case, made with this activity if you have none; a named workout of "
            "another activity is a 400. `scheduled_date` also schedules the "
            "workout on that day, reusing the day's entry if there is one. The "
            "day's planner task for the workout is ticked, as finishing a live "
            "session does. Send an `Idempotency-Key` to make retries replay "
            "the same session instead of logging a second one."
        ),
    )
    @action(detail=False, methods=["post"], url_path="log")
    def log(self, request):
        """Record a session somebody did without recording it live.

        A tennis match, a class, a run with the phone left at home: the
        person types in what it was and how long it took. It is a completed
        session like any other -- it counts towards the stats, ticks the
        planner, and appears in the workout's history -- with
        `is_manual_entry` saying its times were typed rather than measured.

        Its replay goes through the same receipts as every other create.
        """
        return self.idempotent(request, lambda: self._log(request))

    def _log(self, request):
        # With the request: `scheduled_date` is held to the person's own calendar.
        payload = ActivityLogSerializer(data=request.data, context=self.get_serializer_context())
        payload.is_valid(raise_exception=True)
        data = payload.validated_data

        with transaction.atomic():
            # The account lock every receipt writer takes (and this one may
            # already hold, through `idempotent`). Here it also stops two logs
            # naming one new workout from both trying to create it, which the
            # unique name would turn into a 500 for the second.
            owner = RepbaseUser.objects.select_for_update().get(pk=self.owner_profile().pk)
            workout = self._workout_for_log(owner, data)
            if data.get("scheduled_date") is not None:
                # Unique per workout and day, so a second log of the same day
                # reuses the entry rather than failing on it.
                WorkoutSchedule.objects.get_or_create(
                    owner=owner, workout=workout, scheduled_date=data["scheduled_date"]
                )
            distance = data.get("manual_distance_km")
            session = WorkoutSession.objects.create(
                repbase_user=owner,
                workout=workout,
                status=WorkoutSession.Status.COMPLETED,
                started_at=data["started_at"],
                ended_at=data["ended_at"],
                is_manual_entry=True,
                perceived_effort=data.get("perceived_effort"),
                manual_calories_kcal=data.get("manual_calories_kcal"),
                manual_distance_km=distance,
                # A logged session has no track and no Health record, so the
                # typed distance is its recorded one; see set_manual_distance.
                recorded_distance_km=distance,
                notes=data.get("notes", ""),
                activity_details=data.get("activity_details", {}),
            )
            # The same tick `end` gives, for the same reason: the training
            # happened, and the planner should say so. See planner_tasks_for.
            planner_tasks_for(session).filter(completed_at__isnull=True).update(
                completed_at=session.ended_at, updated_at=timezone.now()
            )
        return Response(self.get_serializer(session).data, status=status.HTTP_201_CREATED)

    @staticmethod
    def _workout_for_log(owner, data):
        """The workout a log belongs to, found or made; refused if it is
        something else.

        A log never changes a workout's activity. Logging tennis against a
        workout that is a run would turn the run's whole history into tennis,
        so it is refused, naming what the workout is, and the person can pick
        another name.

        Someone else's workout is refused exactly as a missing one is, naming
        the field and saying nothing about whether the row exists -- the same
        answer `source_for` gives a post's source.
        """
        activity = data["activity"]
        if data.get("workout") is not None:
            workout = WorkoutTemplate.objects.filter(pk=data["workout"], owner=owner).first()
            if workout is None:
                raise ValidationError({"workout": "No workout of yours with that id."})
            if workout.activity_or_default != activity:
                raise ValidationError(
                    {
                        "activity": (
                            f"That workout is {activity_label(workout.activity_or_default)}, "
                            f"not {activity_label(activity)}."
                        )
                    }
                )
            return workout

        name = data["workout_name"]
        named = WorkoutTemplate.objects.filter(owner=owner, name__iexact=name)
        # Names are unique exactly, not ignoring case, so "Tennis" and
        # "tennis" can both exist. The exact spelling wins, then the oldest.
        workout = named.filter(name=name).first() or named.order_by("pk").first()
        if workout is None:
            return WorkoutTemplate.objects.create(
                owner=owner,
                name=name,
                activity=activity,
                workout_type=ACTIVITIES[activity].family,
            )
        if workout.activity_or_default != activity:
            raise ValidationError(
                {
                    "workout_name": (
                        f'Your workout "{workout.name}" is '
                        f"{activity_label(workout.activity_or_default)}, not "
                        f"{activity_label(activity)}. Log it as "
                        f"{activity_label(workout.activity_or_default)}, or "
                        f"give this one another name."
                    )
                }
            )
        return workout

    @extend_schema(
        request=SessionCardioSerializer,
        responses=WorkoutSessionSerializer,
    )
    @action(detail=True, methods=["post"])
    def cardio(self, request, pk=None):
        """Record the cardio finisher performed after this session.

        Written onto the session rather than creating a second one, because a
        workout and the cardio that followed it are one training session.
        Allowed after the session has ended, since the finisher happens after
        the exercises are done.
        """
        session = get_object_or_404(self.get_queryset(), pk=pk)
        payload = SessionCardioSerializer(data=request.data)
        payload.is_valid(raise_exception=True)

        session.cardio_machine = payload.validated_data["machine"]
        session.cardio_seconds = payload.validated_data["seconds"]
        session.cardio_distance_km = payload.validated_data.get("distance_km")
        session.save(
            update_fields=[
                "cardio_machine",
                "cardio_seconds",
                "cardio_distance_km",
                "updated_at",
            ]
        )
        return Response(self.get_serializer(session).data)

    @extend_schema(request=None, responses=PersonalRecordSerializer(many=True))
    # A session sets a handful of records at most, so the whole list is
    # returned at once. Without disabling the paginator the schema would
    # promise a paged envelope the response does not send.
    @action(detail=True, methods=["get"], pagination_class=None)
    def records(self, request, pk=None):
        """Bests set during this session that beat everything logged before.

        Kept off the session list, where it would run a history query per
        exercise for every session returned.
        """
        session = get_object_or_404(self.get_queryset(), pk=pk)
        return Response(
            PersonalRecordSerializer(
                session.personal_records(),
                many=True,
            ).data
        )

    @extend_schema(
        request=SessionReorderSerializer,
        responses=SessionExerciseSerializer(many=True),
        description=(
            "Put an active session's exercises in a new order, all at once. "
            "The body lists every SessionExercise id of the session exactly "
            "once; they are renumbered 1 to n in that order and the session's "
            "exercises are returned in it. A list that leaves one out, repeats "
            "one or names another session's is a 400 and changes nothing, as "
            "is a session that is planned or completed. Sending the same list "
            "again changes nothing."
        ),
    )
    # The whole list comes back, like `records`: a session's exercises are a
    # screenful, and a paged envelope would only make the reply harder to use.
    @action(detail=True, methods=["post"], pagination_class=None)
    def reorder(self, request, pk=None):
        """Renumber a session's exercises in one step.

        One request rather than a PATCH per row, because the rows cannot be
        moved one at a time: `unique_exercise_order_per_session` refuses the
        intermediate state of every swap, so a client exchanging two exercises
        had to invent a spare number for one of them first, and a failure
        halfway left the session in an order nobody chose.

        Only while the session is active. A completed session is a record of
        the order the training happened in -- the post built from it and the
        history screen read that order -- and rewriting it afterwards would
        change what it says happened. A planned one is refused too, for now:
        nothing needs it yet, and allowing it later is an additive change,
        where taking it back once clients relied on it would not be.
        """
        payload = SessionReorderSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        wanted = payload.validated_data["session_exercises"]

        with transaction.atomic():
            # Locked so two reorders of one session (a retry racing the
            # original) are applied one after the other rather than
            # interleaved into an order neither asked for.
            session = get_object_or_404(
                self.scope_to_owner(WorkoutSession.objects.select_for_update()),
                pk=pk,
            )
            if session.status != WorkoutSession.Status.ACTIVE:
                raise ValidationError(
                    {"detail": "Only an active session's exercises can be reordered."}
                )
            rows = list(session.session_exercises.all())
            by_id = {row.pk: row for row in rows}
            if set(wanted) != set(by_id):
                raise ValidationError(
                    {
                        "session_exercises": (
                            "List every exercise of this session exactly once. "
                            "Reload the session and try again."
                        )
                    }
                )

            # Two passes, so no statement ever needs a number another row
            # still holds. First every row moves to a spare number: above n,
            # so clear of the final 1..n, and skipping the numbers rows hold
            # now, so clear of each other. Then each takes its place. Spare
            # numbers are counted up from n rather than offset from the
            # largest order, which could be near the column's limit; these are
            # never more than 2n. Works the same on SQLite and PostgreSQL,
            # neither of which defers the unique check to the end of a
            # statement.
            taken = {row.order for row in rows}
            spare = (
                number
                for number in itertools.count(len(rows) + 1)
                if number not in taken
            )
            for row in rows:
                row.order = next(spare)
            SessionExercise.objects.bulk_update(rows, ["order"])

            ordered = [by_id[row_id] for row_id in wanted]
            for position, row in enumerate(ordered, start=1):
                row.order = position
            SessionExercise.objects.bulk_update(ordered, ["order"])

        return Response(
            SessionExerciseSerializer(
                session.session_exercises.select_related("exercise").order_by("order", "id"),
                many=True,
                context=self.get_serializer_context(),
            ).data
        )

    @extend_schema(
        methods=["GET"],
        request=None,
        responses=SessionRoutePointSerializer(many=True),
    )
    @extend_schema(
        methods=["POST"],
        request=SessionRouteUploadSerializer,
        responses=WorkoutSessionSerializer,
    )
    @action(detail=True, methods=["get", "post"])
    def route(self, request, pk=None):
        """Read or append the GPS track recorded during a session.

        Uploaded points are stored raw; distance and pace are derived from them
        on the server so every client agrees on the result.
        """
        session = get_object_or_404(self.get_queryset(), pk=pk)

        if request.method == "GET":
            return Response(
                SessionRoutePointSerializer(
                    session.route_points.all(),
                    many=True,
                ).data
            )

        upload = SessionRouteUploadSerializer(data=request.data)
        upload.is_valid(raise_exception=True)

        with transaction.atomic():
            session = get_object_or_404(
                self.scope_to_owner(WorkoutSession.objects.select_for_update()), pk=pk
            )
            # Lock the parent for concurrent retries and deduplicate exact
            # samples, including overlapping batches and duplicates in a batch.
            fields = ('recorded_at', 'latitude', 'longitude', 'speed_mps', 'altitude_m')
            points = upload.validated_data['points']
            timestamps = [point['recorded_at'] for point in points]
            known = set(session.route_points.filter(recorded_at__in=timestamps).values_list(*fields))
            new_points = []
            for point in points:
                key = tuple(point.get(field) for field in fields)
                if key not in known:
                    known.add(key)
                    new_points.append(SessionRoutePoint(session=session, **point))
            if not new_points:
                # A retry of a track already stored. Nothing changed, so the
                # summary has not either, and re-reading every point to work
                # it out again is the expensive half of this request.
                return Response(self.get_serializer(session).data)
            # The per-upload cap alone bounded nothing: a session took 20,000
            # more points on every request, and each request re-read all of
            # them, so uploads grew slower until they held a worker for
            # minutes. The app sends a whole track once, so a real session
            # never comes near this.
            if session.route_points.count() + len(new_points) > MAX_ROUTE_POINTS_PER_SESSION:
                raise ValidationError(
                    {"points": "This session already has as long a route as one session can hold."}
                )
            SessionRoutePoint.objects.bulk_create(new_points)
            # Everything the track implies, worked out here because this is
            # the only place points ever change. Serialising a session then
            # reads seven stored values instead of walking the whole track
            # once per value, which is what the session list was doing fifty
            # sessions at a time.
            summary = session.recompute_route_summary()
            distance = summary["route_distance_km"]
            if distance is not None:
                session.recorded_distance_km = round(distance, 3)
            session.save(
                update_fields=["route_summary", "recorded_distance_km", "updated_at"]
            )

        # 200, matching the documented contract and the start/end actions.
        return Response(self.get_serializer(session).data)


@extend_schema_view(
    list=extend_schema(
        parameters=[
            OpenApiParameter(
                name="session",
                type=int,
                location=OpenApiParameter.QUERY,
                description=(
                    "Return only the exercises belonging to this session. "
                    "The filter already worked; undeclared, a client had to "
                    "read every session-exercise row it owns in order to "
                    "open one session."
                ),
            ),
        ]
    )
)
class SessionExerciseViewSet(IdempotentCreateMixin, OwnedViewSetMixin, viewsets.ModelViewSet):
    queryset = SessionExercise.objects.select_related("session", "exercise")
    serializer_class = SessionExerciseSerializer
    permission_classes = [IsAuthenticated]
    owner_lookup = "session__repbase_user"

    def get_queryset(self):
        queryset = self.scope_to_owner(super().get_queryset())
        session = id_param(self.request, "session")
        return queryset.filter(session_id=session) if session else queryset


@extend_schema_view(
    list=extend_schema(
        parameters=[
            OpenApiParameter(
                name="session_exercise",
                type=int,
                location=OpenApiParameter.QUERY,
                description="Return only the sets logged against this session exercise.",
            ),
            OpenApiParameter(
                name="session",
                type=int,
                location=OpenApiParameter.QUERY,
                description=(
                    "Return every set logged in this session, across all of "
                    "its exercises. Lets a client read one whole session in a "
                    "single request instead of one request per exercise."
                ),
            ),
        ]
    )
)
class SetEntryViewSet(IdempotentCreateMixin, OwnedViewSetMixin, viewsets.ModelViewSet):
    queryset = SetEntry.objects.select_related(
        "session_exercise__session__repbase_user"
    )
    serializer_class = SetEntrySerializer
    permission_classes = [IsAuthenticated]
    owner_lookup = "session_exercise__session__repbase_user"

    def get_queryset(self):
        queryset = self.scope_to_owner(super().get_queryset())
        session_exercise = id_param(self.request, "session_exercise")
        if session_exercise:
            queryset = queryset.filter(session_exercise_id=session_exercise)
        # Whole session at once. Showing what was lifted last time needs every
        # set of the previous session, and asking exercise by exercise costs a
        # request per exercise for data one query already has.
        session = id_param(self.request, "session")
        if session:
            queryset = queryset.filter(session_exercise__session_id=session)
        return queryset


class BodyWeightEntryViewSet(OwnedViewSetMixin, viewsets.ModelViewSet):
    queryset = BodyWeightEntry.objects.select_related("owner")
    serializer_class = BodyWeightEntrySerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return self.scope_to_owner(super().get_queryset())

    def perform_create(self, serializer):
        serializer.save(owner=self.owner_profile())


class ExerciseProgressView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="workout_name",
                type=str,
                location=OpenApiParameter.QUERY,
                description=(
                    "Only count sets performed in workouts with this name, "
                    "matched without regard to case. Keeps one workout's "
                    "history of a lift separate from another's."
                ),
            )
        ],
        responses=ExerciseProgressPointSerializer(many=True),
    )
    def get(self, request, exercise_id):
        profile = profile_for(request.user)
        # Warm-ups are left off the chart. They are light by design, so every
        # session would draw a dip to the warm-up weight before climbing to the
        # working sets, and the line would show the warm-up routine instead of
        # whether the lift is going up.
        entries = (
            SetEntry.objects.filter(
                session_exercise__session__repbase_user=profile,
                session_exercise__exercise_id=exercise_id,
                completed_at__isnull=False,
                weight_kg__isnull=False,
                reps__isnull=False,
            )
            .exclude(set_type=SetType.WARMUP)
            .select_related("session_exercise")
            .order_by("completed_at")
        )

        workout_name = request.query_params.get("workout_name")
        if workout_name:
            entries = entries.filter(
                session_exercise__session__workout__name__iexact=workout_name
            )
        points = [
            {
                "completed_at": entry.completed_at,
                "weight_kg": entry.weight_kg,
                "reps": entry.reps,
                "volume_kg": entry.weight_kg * Decimal(entry.reps),
                "session": entry.session_exercise.session_id,
            }
            for entry in entries
        ]
        return Response(ExerciseProgressPointSerializer(points, many=True).data)


class FeedCursorPagination(pagination.CursorPagination):
    """Keyset paging for a list that is being written to while it is read.

    Numbered pages shift under the reader: someone they follow posts, everything
    slides down one, and page two returns a post page one already showed while
    hiding the one it displaced. A cursor names a position in the ordering
    instead of a distance from the top, so a page boundary means the same thing
    after that write as before it.

    A page size above the maximum is refused, not quietly reduced. A client that
    asked for 200 and got 50 cannot tell that from a feed with 50 posts left in
    it, and carries on paging in strides the server is not using.
    """

    #: A feed is read by scrolling and the cards are heavy — an author, a
    #: snapshot and its rows each. Twenty is a screen or two of work per request
    #: rather than the fifty the paged endpoints elsewhere in this API return.
    page_size = 20
    max_page_size = 50
    page_size_query_param = "page_size"
    #: Matches Post.Meta.ordering and the index the feed walks. The id is what
    #: makes the order total: two posts written in the same instant would
    #: otherwise sit in whatever order the database felt like, and a boundary
    #: drawn between them would repeat one page's last row or skip it.
    ordering = ("-published_at", "-id")

    def get_page_size(self, request):
        # Replaced rather than called and then checked: DRF runs the requested
        # size through a positive-int helper with a cutoff, and by the time that
        # returns, the number the client actually asked for is gone.
        raw = request.query_params.get(self.page_size_query_param)
        if raw is None:
            return self.page_size
        try:
            size = int(raw)
        except (TypeError, ValueError):
            raise ValidationError({"page_size": "Page size must be a whole number."})
        if size < 1:
            raise ValidationError({"page_size": "Page size must be at least 1."})
        if size > self.max_page_size:
            raise ValidationError(
                {"page_size": f"Page size may not be more than {self.max_page_size}."}
            )
        return size


#: A post anybody signed in could read: what a public total counts. Kept as
#: one expression so the take count on a card and the use count on a sound
#: cannot come to mean different things.
PUBLIC_AND_STANDING = Q(
    is_hidden=False, moderation_status="approved", published_at__isnull=False,
    moderation_child_hold=False, visibility="public",
    author__is_profile_public=True, author__user__is_active=True,
)


def annotate_social_counts(viewer, queryset):
    """Add the like, comment and repost figures a card shows.

    Subqueries rather than `Count` with joins. Three counts pulled through
    three multi-valued relations in one query multiply out: a post with four
    likes and three comments reports twelve of each. The usual repair is
    `distinct=True` on every aggregate, which is a full pass per count; a
    correlated subquery is one indexed lookup and cannot inflate a row.
    """
    def total(model, field, *, original=False):
        rows = model.objects.all()
        if model is PostComment:
            rows = visible_comments_for(viewer, rows)
        return Coalesce(
            Subquery(
                rows.filter(**{field: source if original else OuterRef("pk")})
                .order_by()
                .values(field)
                .annotate(n=Count("pk"))
                .values("n")[:1]
            ),
            Value(0),
        )

    # Likes, reposts and saves follow the original; comment threads stay
    # on the individual post. No extra queries per card.
    # A take has its own snapshot and therefore still uses its own pk.
    source = Coalesce(OuterRef("repost_of_id"), OuterRef("pk"))
    return queryset.annotate(
        like_total=total(PostLike, "post", original=True),
        comment_total=total(PostComment, "post"),
        repost_total=total(Post, "repost_of", original=True),
        viewer_liked=Exists(
            PostLike.objects.filter(post=source, user=viewer)
        ),
        viewer_reposted=Exists(
            Post.objects.filter(repost_of=source, author=viewer)
        ),
        tried_total=total(PostTried, "post"),
        viewer_tried=Exists(PostTried.objects.filter(post=OuterRef("pk"), user=viewer)),
        # Whether this reader already took a copy. Annotated rather than
        # asked per row: the button that reads it is on every card in the
        # feed, and a query each would be a page of them.
        #
        # A post carries a workout or a meal, never both, so at most one of
        # these can be true and the app needs only the pair OR-ed together.
        # Responses anybody could see, so the number is the same for every
        # reader and never says who somebody else can and cannot see.
        take_total=Coalesce(
            Subquery(
                Post.objects.filter(source_post=OuterRef("pk"), is_take=True)
                .filter(PUBLIC_AND_STANDING)
                .order_by().values("source_post").annotate(n=Count("pk")).values("n")[:1]
            ),
            Value(0),
        ),
        viewer_saved=Exists(
            WorkoutTemplate.objects.filter(source_post=source, owner=viewer)
        )
        | Exists(
            SavedFoodMeal.objects.filter(source_post=source, owner=viewer)
        )
        | Exists(
            Cookbook.objects.filter(source_post=source, owner=viewer)
        ),
    )


def without_blocked_authors(viewer, queryset, field='author'):
    blocked = Block.objects.filter(
        Q(blocker=viewer, blocked=OuterRef(field)) | Q(blocker=OuterRef(field), blocked=viewer))
    return queryset.filter(~Exists(blocked))


def visible_comments_for(viewer, queryset):
    # A suspended account's comments go with it, as its posts do below.
    return without_blocked_authors(viewer, without_blocked_authors(viewer, queryset),
                                   'parent__author').filter(is_hidden=False).exclude(parent__is_hidden=True).filter(
        author__user__is_active=True)


def visible_posts_for(viewer, queryset, include_reposts=True):
    """Narrow a post queryset to what one person is allowed to see.

    Both tests are correlated `Exists` subqueries rather than joins onto the
    follow and block tables. An OR that reaches through a multi-valued relation
    returns a row per matching related row, and two people who have blocked each
    other have two block rows, so a join would hand the same post to the
    paginator twice. The usual repair is `.distinct()`, which corrupts a count
    on one side and a cursor walk on the other. A subquery adds a column, never
    a row.

    `author=viewer` sits outside the block clause deliberately. Nobody can block
    themself — the model forbids it — and an author's own private post has to
    stay visible to them, which is the single case where visibility is not
    consulted at all.

    A closed profile narrows everything its owner has posted to the people
    following them. That test sits alongside each post's own visibility rather
    than replacing it, so opening a profile back up does not widen a post its
    author had already narrowed by hand.

    There is no superuser bypass here, unlike `scope_to_owner`. `private` is a
    user's word for author-only, and an account with a staff flag is still a
    reader.

    A media post with nothing yet to show is its author's alone, whatever its
    visibility says. Its clip is still uploading, processing or waiting for
    review, or failed, and a caption over an empty frame is not what anybody
    else was meant to see. It reaches its readers the moment the clip is ready
    and approved, with no second publish.
    """
    follows_author = Follow.objects.filter(
        follower=viewer,
        following=OuterRef("author"),
    )
    blocked_either_way = Block.objects.filter(
        Q(blocker=viewer, blocked=OuterRef("author"))
        | Q(blocker=OuterRef("author"), blocked=viewer)
    )
    watchable_clip = PostVideo.objects.filter(
        post=OuterRef("pk"),
        processing_state="ready",
        status=PostVideo.Status.APPROVED,
    )
    has_something_to_show = (
        ~Q(kind=Post.Kind.MEDIA)
        | (Q(image__isnull=False) & ~Q(image=""))
        | Q(Exists(watchable_clip))
    )
    result = queryset.annotate(
        viewer_follows_author=Exists(follows_author),
        viewer_is_blocked=Exists(blocked_either_way),
    ).exclude(
        # Taken down by a moderator. Excluded before the visibility rules
        # rather than inside them, so the author's own unconditional access
        # below cannot put it back.
        is_hidden=True
    ).filter(
        moderation_status='approved', published_at__isnull=False, moderation_child_hold=False
    ).filter(
        # Suspended. MODERATION_OPERATIONS.md suspends an abusive account by
        # clearing User.is_active, which stopped its token working and left
        # everything it had posted in every feed. A suspension that leaves
        # the abuse up is not much of one. Reversible like hiding: setting
        # the flag back brings it all back.
        author__user__is_active=True
    ).filter(
        Q(author=viewer)
        | (
            Q(viewer_is_blocked=False)
            # Whose profile it is, before what the post says about itself.
            & (
                Q(author__is_profile_public=True)
                | Q(viewer_follows_author=True)
            )
            & (
                Q(visibility=Post.Visibility.PUBLIC)
                | Q(visibility=Post.Visibility.FOLLOWERS, viewer_follows_author=True)
            )
            & has_something_to_show
        )
    )
    if include_reposts:
        originals = visible_posts_for(viewer, Post.objects.filter(repost_of__isnull=True), include_reposts=False)
        result = result.filter(~Q(kind=Post.Kind.REPOST) | Q(repost_of__in=originals))
    return result


#: The query parameter a list of posts takes to leave the exercise and food
#: rows out of its cards, and the two things it may say.
ATTACHMENTS_PARAMETER = OpenApiParameter(
    name="attachments",
    type=str,
    enum=["full", "summary"],
    location=OpenApiParameter.QUERY,
    description=(
        "How much of each posted workout or recipe to send. `full`, the "
        "default, sends every exercise and food. `summary` sends the title "
        "and totals a card prints and leaves `exercises`, `entries` and "
        "`cooking_instructions` empty, with `details_included` false; read "
        "the post itself for the rest."
    ),
)


def wants_summaries(request):
    """Whether a list was asked for with `?attachments=summary`."""
    raw = request.query_params.get("attachments")
    if raw is None or raw == "full":
        return False
    if raw == "summary":
        return True
    # Refused rather than guessed at, like every other closed parameter here.
    raise ValidationError({"attachments": "Use full or summary."})


class AttachmentDetailMixin:
    """A list of post cards that can be asked for without their rows.

    The queryset and the serializer are told together, from the one
    parameter: the rows are not loaded, and the serializer does not go
    looking for them.
    """

    def get_serializer_context(self):
        context = super().get_serializer_context()
        if getattr(self, "action", None) in self.summarisable_actions and wants_summaries(self.request):
            context["attachments"] = "summary"
        return context

    #: The actions that answer with a page of cards.
    summarisable_actions = ("list", "takes")

    def cards(self):
        if getattr(self, "action", None) in self.summarisable_actions and wants_summaries(self.request):
            return posts_for_cards(summary=True)
        return posts_for_cards()


def posts_for_cards(summary=False):
    """Posts with everything a rendered card touches already loaded.

    With `summary`, the exercise and food rows are left out: four of the
    prefetches below, and the bulk of a page's bytes. Only for a serializer
    told the same thing (`AttachmentDetailMixin`), which then never reads
    them.

    A card prints the author's name, photo, gym and disciplines, then the
    snapshot and its rows. Left alone that is six queries a post, so a page of
    fifty is three hundred; the feed is the one endpoint where that is not a
    slow page but an unusable one. Shared by the posts list and the feed so the
    two cannot drift into loading different things.

    The source links are not selected. They are shown to the author as bare ids,
    which are already columns on the post row.

    A repost draws the same card a second time, nested: `RepostedPostSerializer`
    walks `repost_of`'s own author (user, gym, disciplines, prompts, social
    links) and its own workout/meal/planner snapshot, so that chain is loaded
    one level deep alongside the top-level one. Not two: a repost cannot itself
    be reposted, so `repost_of__repost_of` is never read and is never fetched.

    `author__prompts` and `author__social_links` are here for the same reason
    `author__disciplines` already was: `PublicRepbaseUserSerializer` reads them
    off whichever author it is given, top-level or reposted. Leaving either off
    is not a half fix, it is no fix: measured directly, a prefetch queued only
    as `repost_of__author__prompts`, with no `author__prompts` alongside it,
    does not batch at all -- every author on the page, reposted or not, costs
    its own query for that relation, which is the per-row cost this function
    exists to remove. The two have to be prefetched together or neither one
    is. Measured in `RepostFeedQueryCostTests`.
    """
    return Post.objects.select_related(
        "author__user",
        "author__user__accountaccess",
        "author__gym",
        "workout",
        "meal",
        "planner",
        "cookbook",
        # A one-to-one, so a join rather than a prefetch, for the same reason
        # the snapshots are: a clip per card would otherwise be a query per
        # card.
        "video",
        "repost_of__author__user",
        "repost_of__author__user__accountaccess",
        "repost_of__author__gym",
        "repost_of__workout",
        "repost_of__meal",
        "repost_of__planner",
        "repost_of__cookbook",
        "repost_of__video",
    ).defer("cookbook__recipes", "repost_of__cookbook__recipes").prefetch_related(
        "author__disciplines",
        "author__prompts",
        "author__social_links",
        "repost_of__author__disciplines",
        "repost_of__author__prompts",
        "repost_of__author__social_links",
        *(() if summary else (
            "workout__exercises",
            "meal__entries",
            "repost_of__workout__exercises",
            "repost_of__meal__entries",
        )),
    )


def public_text_for_source(source, kind):
    """Everything user-written that a post's snapshot will carry.

    Gathered from the source before anything is created, so the whole
    submission can be reviewed in one call and outside any transaction. It
    used to be read off the finished card, which meant a second provider
    round trip -- up to the eight-second timeout -- held open inside the
    publication transaction, with the row locks that implies.

    The relations walked here are the ones `source_for` prefetches, which is
    not a coincidence: those are what the snapshot builder reads.
    """
    if kind == Post.Kind.COOKBOOK:
        from .cookbook_publication import recipe_snapshot
        return {"name": source.name, "recipes": recipe_snapshot(source)}
    if kind == Post.Kind.WORKOUT:
        return {
            'title': getattr(source.workout, 'name', '') or '',
            'names': [
                {'name': item.exercise.name}
                for item in source.session_exercises.all()
                if item.exercise_id
            ],
        }
    if kind == Post.Kind.MEAL:
        return {
            'name': source.name or '',
            'names': [{'name': entry.name} for entry in source.entries.all()],
        }
    return {'title': source.title or '', 'description': getattr(source, 'notes', '') or ''}


def source_for(author, kind, source_id):
    """The workout, meal or planner entry a post is being made from.

    Loaded with everything the snapshot reads, because the builder walks the
    sets, the foods and the route once each and a lazy relation in there is a
    query per exercise.

    Someone else's id is refused exactly as a missing one is, naming `source_id`
    and saying nothing about whether the row exists. The house answer for a row
    that is not yours is 404 — `scope_to_owner` drops it from the queryset and
    DRF reports what it cannot find — and the reasoning behind that answer holds
    here: a refusal must not become an oracle for other people's training. But
    404 is a statement about the thing in the URL, and the thing in this URL is
    the collection of posts, which is very much there. The id arrived in a
    field, so the refusal belongs to that field, which is what every other
    cross-owner check in this codebase does. 403 is wrong under either reading:
    it answers "that row exists, and it is not yours".
    """
    if kind == Post.Kind.COOKBOOK:
        from .models import Cookbook
        from .cookbook_publication import recipe_snapshot
        source = Cookbook.objects.filter(pk=source_id, owner=author).prefetch_related("recipes__ingredients").first()
        if source is None:
            raise ValidationError({"source_id": "Choose one of your cookbooks."})
        recipe_snapshot(source)
        return source
    if kind == Post.Kind.WORKOUT:
        source = (
            WorkoutSession.objects.filter(pk=source_id, repbase_user=author)
            .select_related("workout")
            .prefetch_related(
                "session_exercises__exercise",
                "session_exercises__sets",
                "route_points",
            )
            .first()
        )
    elif kind == Post.Kind.MEAL:
        source = (
            FoodMeal.objects.filter(pk=source_id, owner=author)
            .prefetch_related("entries")
            .first()
        )
    else:
        # kind reached here through a closed ChoiceField, so the last branch is
        # the planner and there is no fourth case to fall through to.
        source = PlannerEntry.objects.filter(pk=source_id, owner=author).first()

    if source is None:
        raise ValidationError(
            {"source_id": "No workout, meal or planner entry of yours with that id."}
        )

    # Two sources that load perfectly well and make an unreadable card. Refusing
    # them at post time costs one comparison; a feed full of blank cards costs
    # the feature.
    if kind == Post.Kind.WORKOUT and source.status != WorkoutSession.Status.COMPLETED:
        raise ValidationError({"source_id": "Only a finished session can be posted."})
    # Asked of the prefetched rows rather than with .exists(), which would go
    # back to the database and throw the prefetch away.
    if kind == Post.Kind.MEAL and not source.entries.all():
        raise ValidationError({"source_id": "A meal with no foods in it has nothing to show."})
    return source


def as_decimal(value):
    """A model property's float as a Decimal that means what it printed.

    The route figures come back from `round(total, 3)` as floats, and
    Decimal(0.1) is not one tenth. Going through the printed form is what keeps
    the stored number the same number the session reported.
    """
    return None if value is None else Decimal(str(value))


def whole_seconds(value):
    """Seconds a card can print, from a session property that reports fractions."""
    return None if value is None else int(round(value))


def snapshot_workout(post, session, shows_weights=True):
    """Copy a finished session onto a post.

    The route figures are read once here and stored as numbers. Each of those
    properties walks the whole point list, so a feed page that computed them at
    render time would walk fifty lists to draw one screen. The points themselves
    are never copied: the first and last fix of a run from home is a home
    address.
    """
    has_cardio = session.cardio_machine is not None and session.cardio_seconds is not None
    workout = PostWorkout.objects.create(
        post=post,
        # An ad-hoc session has no template and so no name. "Workout" beside the
        # date the card already prints still reads as a sentence, and a non-null
        # column means every card has something to put at the top.
        title=session.workout.name if session.workout_id else "Workout",
        workout_type=session.workout.workout_type if session.workout_id else None,
        activity=session.workout.activity_or_default if session.workout_id else None,
        performed_at=session.ended_at or session.started_at or session.created_at,
        duration_seconds=whole_seconds(session.duration_seconds),
        # The finisher goes over whole or not at all: a machine with no time, or
        # a time with no machine, gives a card nothing to draw.
        cardio_machine=session.cardio_machine if has_cardio else None,
        cardio_seconds=session.cardio_seconds if has_cardio else None,
        cardio_distance_km=session.cardio_distance_km if has_cardio else None,
        route_distance_km=as_decimal(session.route_distance_km),
        pace_seconds_per_km=whole_seconds(session.pace_seconds_per_km),
        elevation_gain_m=as_decimal(session.elevation_gain_m),
    )

    rows = []
    for session_exercise in session.session_exercises.all():
        # A set counts when it recorded a weight, a rep count or a distance.
        # The records and progress queries instead count sets carrying a
        # completed_at, which is the app's tick; whether the app writes that for
        # every set a user ticks is not visible from the backend, and a set with
        # numbers in it was plainly performed.
        sets = [
            entry
            for entry in session_exercise.sets.all()
            if entry.weight_kg is not None
            or entry.reps is not None
            or entry.distance_km is not None
        ]
        if not sets:
            # Planned and skipped. A row reading "Bench Press, 0 sets" is not
            # what the person did, and the post is a record of what they did.
            continue

        weighted = [entry for entry in sets if entry.weight_kg is not None]
        top = max(weighted, key=lambda entry: (entry.weight_kg, entry.reps or 0), default=None)
        reps = [entry.reps for entry in sets if entry.reps is not None]
        volumes = [
            entry.weight_kg * Decimal(entry.reps)
            for entry in sets
            if entry.weight_kg is not None and entry.reps is not None
        ]
        distances = [entry.distance_km for entry in sets if entry.distance_km is not None]
        rows.append(
            PostWorkoutExercise(
                post_workout=workout,
                name=session_exercise.exercise.name,
                order=session_exercise.order,
                set_count=len(sets),
                # None rather than zero throughout: a bodyweight session and an
                # unlogged one must not both read "0 kg".
                # Held back at the author's word, and so never stored.
                # Reps stay: "4 x 8" is what was done, and it is the load
                # people are shy about, not the count.
                top_set_weight_kg=(
                    top.weight_kg if shows_weights and top is not None else None
                ),
                top_set_reps=top.reps if top is not None else None,
                total_reps=sum(reps) if reps else None,
                volume_kg=sum(volumes) if shows_weights and volumes else None,
                distance_km=sum(distances) if distances else None,
            )
        )
    PostWorkoutExercise.objects.bulk_create(rows)
    # The card's figures, added up now from the rows just written so a feed
    # page never has to load them to print three numbers.
    workout.summarise(rows)
    workout.save(update_fields=["exercise_count", "total_set_count", "total_volume_kg"])


def snapshot_meal(post, meal, cooking_instructions=""):
    """Copy a meal and its foods onto a post.

    Per-serving figures and the serving count are copied separately, exactly as
    FoodEntry holds them, so both sides multiply the same two numbers and the
    total under a card cannot come out different from the one beside the live
    meal it was taken from.
    """
    snapshot = PostMeal.objects.create(
        post=post,
        name=meal.name,
        date=meal.date,
        cooking_instructions=cooking_instructions,
    )
    rows = [
        PostMealEntry(
            post_meal=snapshot,
            name=entry.name,
            servings=entry.servings,
            calories=entry.calories,
            protein_grams=entry.protein_grams,
            carbohydrate_grams=entry.carbohydrate_grams,
            fat_grams=entry.fat_grams,
            position=entry.position,
            **food_metadata_snapshot(entry),
        )
        for entry in meal.entries.all()
    ]
    PostMealEntry.objects.bulk_create(rows)
    snapshot.summarise(rows)
    snapshot.save(update_fields=[
        "entry_count", *(f"total_{field}" for field in PostMeal.SUMMED),
    ])


def snapshot_planner(post, entry):
    """Copy a planner entry onto a post.

    Notes are left behind. They were written by someone who had nowhere to
    publish them, and carrying them into a post discloses old text after the
    fact.
    """
    PostPlannerEntry.objects.create(
        post=post,
        kind=entry.kind,
        title=entry.title,
        category=entry.category,
        scheduled_date=entry.scheduled_date,
        scheduled_time=entry.scheduled_time,
        is_complete=entry.is_complete,
    )


@transaction.atomic
def create_post_from_source(
    author,
    kind,
    source,
    caption,
    visibility,
    shows_weights=True,
    cooking_instructions="",
    publication=None,
):
    """Freeze a source object into a post.

    `publication` is the rest of what the post says about itself -- what it is
    a take of, its sound, topics, language and who may reuse it -- as column
    values already resolved and checked by `core.publication`.

    The client sends which object it is and nothing about its contents, so the
    numbers in a post are numbers the server read out of that person's own
    training. A body carrying the snapshot would let anyone post a five hundred
    kilogram squat.

    What this reads is the session, the meal or the entry, and nothing else. In
    particular it never reads RepbaseUser.weight_kg or BodyWeightEntry: a
    bodyweight-inclusive volume, the way some lifting apps report pull-ups,
    would turn a measurement the profile keeps behind `shows_weight` into a
    public number a reader can subtract back out.

    Atomic because a post whose snapshot half wrote renders as a blank card, and
    the post row is what the feed joins from — it would keep rendering blank on
    every page load for as long as it existed.
    """
    post = Post.objects.create(
        author=author,
        kind=kind,
        caption=caption,
        visibility=visibility,
        source_session=source if kind == Post.Kind.WORKOUT else None,
        source_meal=source if kind == Post.Kind.MEAL else None,
        source_planner_entry=source if kind == Post.Kind.PLANNER else None,
        shows_weights=shows_weights,
        hashtags=hashtags_in(caption),
        **(publication or {}),
    )
    write_hashtags(post, save=False)
    if kind == Post.Kind.WORKOUT:
        snapshot_workout(post, source, shows_weights=shows_weights)
    elif kind == Post.Kind.MEAL:
        snapshot_meal(post, source, cooking_instructions=cooking_instructions)
    elif kind == Post.Kind.PLANNER:
        snapshot_planner(post, source)
    elif kind == Post.Kind.COOKBOOK:
        from .models import PostCookbook
        from .cookbook_publication import recipe_snapshot
        recipes = recipe_snapshot(source)
        PostCookbook.objects.create(post=post, name=source.name, recipe_count=len(recipes), recipes=recipes)
    # A media post has no snapshot: its photo or clip is the post.
    return post


class PreviousSetsView(OwnedViewSetMixin, APIView):
    """What this user last lifted, per exercise.

    One pass over their own set entries, newest first, keeping the first
    occurrence of each (exercise, set number). The app used to do this by
    reading recent sessions one at a time until it found one that had logged
    something, which fails quietly on a run of sessions started and abandoned
    -- and that run is nine long on real data.

    Scoped to the caller throughout. Somebody else's numbers are not a hint,
    they are somebody else's training.
    """

    permission_classes = [IsAuthenticated]
    owner_lookup = "repbase_user"

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="exclude_session",
                type=int,
                location=OpenApiParameter.QUERY,
                description=(
                    "Ignore this session, which is the one being logged now."
                ),
            ),
            OpenApiParameter(
                name="workout",
                type=int,
                location=OpenApiParameter.QUERY,
                description=(
                    "Only exercises in this workout. Narrows the answer to "
                    "what the screen is about to draw."
                ),
            ),
        ],
        responses=PreviousSetSerializer(many=True),
    )
    def get(self, request):
        owner = self.owner_profile()

        entries = (
            SetEntry.objects.filter(
                session_exercise__session__repbase_user=owner,
                session_exercise__session__status=WorkoutSession.Status.COMPLETED,
            )
            .exclude(weight_kg__isnull=True, reps__isnull=True)
            .select_related("session_exercise__session")
            .order_by("-session_exercise__session__started_at", "-id")
        )

        exclude = id_param(request, "exclude_session")
        if exclude:
            entries = entries.exclude(session_exercise__session_id=exclude)

        workout = id_param(request, "workout")
        if workout:
            entries = entries.filter(
                session_exercise__exercise__workout_entries__workout_id=workout
            )

        # Newest first, so the first time an (exercise, set) pair is seen is
        # the most recent one. Capped: a long history is a long scan, and
        # nothing past the first occurrence of each pair is ever used.
        seen = {}
        for entry in entries[:600]:
            key = (entry.session_exercise.exercise_id, entry.set_number)
            if key in seen:
                continue
            seen[key] = {
                "exercise": entry.session_exercise.exercise_id,
                "set_number": entry.set_number,
                "weight_kg": entry.weight_kg,
                "reps": entry.reps,
                "performed_at": entry.session_exercise.session.started_at,
                "set_type": entry.set_type,
            }

        return Response(
            PreviousSetSerializer(list(seen.values()), many=True).data
        )


@extend_schema_view(
    list=extend_schema(
        parameters=[
            ATTACHMENTS_PARAMETER,
            OpenApiParameter(
                name="prompt",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Return only posts answering this prompt, by its code.",
            ),
            OpenApiParameter(
                name="author",
                type=int,
                location=OpenApiParameter.QUERY,
                description=(
                    "Return only posts by this user, still filtered by what the "
                    "reader is allowed to see."
                ),
            ),
            OpenApiParameter(
                name="search",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description=(
                    "Return only posts matching this, ignoring case: the "
                    "caption, the author's username or name, the title of the "
                    "workout, meal or planner entry attached, or the name of a "
                    "food or exercise inside it — so a meal posted as "
                    "\"Meal 1\" is still found by the chicken in it. Narrows "
                    "what the reader is already allowed to see and never "
                    "widens it, so a post hidden from them stays hidden "
                    "however well it matches. Combines with `author` when both "
                    "are given."
                ),
            ),
            OpenApiParameter(
                name="from_following",
                type=OpenApiTypes.BOOL,
                location=OpenApiParameter.QUERY,
                description=(
                    "Split the list by whether the reader follows the author. "
                    "`true` is the people they follow; `false` is the people "
                    "they do not, and also drops the reader's own posts, "
                    "because a page for finding new people should not open "
                    "with your own. Omitted, the list is everybody. Anything "
                    "other than true or false is a 400 rather than a guess."
                ),
            ),
        ]
    ),
    create=extend_schema(
        request=CreatePostSerializer,
        responses={201: PostSerializer},
        description=(
            "Post a workout, meal or planner entry the requester owns. The "
            "server reads the source and builds the snapshot; the request names "
            "the object and never carries its contents.\n\n"
            "Or post a photo or a clip on its own, with `kind` `media` and no "
            "`source_id`. Send the photo here; send a clip next to "
            "`posts/{id}/video/`, saying so with `expects_video`. A media post "
            "with nothing yet to show -- its clip uploading, processing or "
            "waiting for review -- is visible to its author alone."
        ),
    ),
    partial_update=extend_schema(
        request=UpdatePostSerializer,
        responses={200: PostSerializer},
        description=(
            "Change the caption, who can see this post, who may post a take "
            "of it, its language or its topics. The snapshot records what "
            "happened and is not editable, and neither is what the post is a "
            "take of. Closing a post to takes stops new ones; takes already "
            "posted stay."
        ),
    ),
    # PUT is refused at runtime by http_method_names below. Excluded here as
    # well because I could not check from this machine whether spectacular
    # consults http_method_names before writing the router's method map into the
    # schema, and a documented PUT that answers 405 is worse than no PUT.
    update=extend_schema(exclude=True),
)
@extend_schema_view(
    create=extend_schema(parameters=[MODERATION_CONSENT_PARAMETER]),
    partial_update=extend_schema(parameters=[MODERATION_CONSENT_PARAMETER]),
)
class PostViewSet(AttachmentDetailMixin, ThrottleByActionMixin, OwnedViewSetMixin, viewsets.ModelViewSet):
    """Posts: what someone has chosen to show other people.

    Reading and writing use different querysets on purpose. A reader gets
    everything the visibility rules allow; an author gets their own rows and
    nothing else, so somebody else's post is a 404 to a PATCH for the same
    reason it is a 404 to a GET of a session that is not theirs — it was never
    in the set.
    """

    queryset = posts_for_cards()
    serializer_class = PostSerializer
    permission_classes = [IsAuthenticated]
    # Reading the feed is not the concern; writing something everybody else
    # then sees is. That was the intent of a single "post" scope, which in
    # practice was also spent by every read and every like. Reads now fall
    # under the per-user ceiling alone, publishing keeps its sixty an hour,
    # and the rest get limits sized for what they are.
    action_throttle_scopes = {
        "create": "post",
        "partial_update": "post",
        "destroy": "post",
        # A repost publishes to the reposter's followers, so it is publishing.
        "repost": "post",
        "like": "social",
        "tried": "social",
        "save_workout": "social",
        "save_meal": "social",
        "not_interested": "social",
        "more_like_this": "social",
        "fewer_like_this": "social",
        "report": "report",
        "video": "upload",
    }
    owner_lookup = "author"
    # PATCH without PUT. UpdateModelMixin brings both or neither, and a PUT here
    # would have to accept the snapshot fields it replaces, which is the one
    # thing a post must never take from a client.
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]

    def get_queryset(self):
        profile = self.owner_profile()
        if self.action in ("partial_update", "destroy", "video"):
            # Editing and deleting belong to the author alone. Scoped rather
            # than checked in the handler, which is what makes someone else's
            # post a 404 instead of a 403. Deliberately not scope_to_owner:
            # that lets a superuser through, and a support account rewriting
            # somebody's caption is not a capability this endpoint should have.
            # Attaching a clip is editing.
            return super().get_queryset().filter(author=profile)

        # An author's private submission status is available on their own
        # profile/detail only. Never widen the Following or For You feeds.
        if self.action == 'retrieve':
            base = super().get_queryset()
            visible = visible_posts_for(profile, base).values('pk')
            return annotate_social_counts(profile, base.filter(Q(pk__in=visible) | Q(author=profile, is_hidden=False)))
        if self.action == 'list' and id_param(self.request, 'author') == profile.pk:
            return annotate_social_counts(profile, self.cards().filter(author=profile, is_hidden=False))

        queryset = annotate_social_counts(
            profile, visible_posts_for(profile, self.cards())
        )
        if self.action == "takes":
            return queryset
        if self.action != "list":
            # The author filter is the list's alone: a create reads its own new
            # post back through this queryset, and a stray query string on the
            # POST must not be able to hide it.
            return queryset
        author = id_param(self.request, "author")
        if author:
            queryset = queryset.filter(author_id=author)
        prompt = self.request.query_params.get("prompt")
        if prompt:
            try:
                queryset = queryset.filter(prompt=checked_prompt(prompt))
            except ValueError as error:
                raise ValidationError({"prompt": str(error)})
        return self._matching_search(self._matching_follow_state(queryset))

    def _matching_follow_state(self, queryset):
        """Narrow to the people the reader follows, or to the people they don't.

        `visible_posts_for` has already annotated the follow test, so both
        directions reuse that subquery rather than asking the follow table the
        same question a second time.

        Not-following excludes the reader's own posts as well. They are not
        somebody the reader has not got round to following — they are the
        reader, and a page whose whole purpose is finding new people should
        not open with your own lunch. Nothing is lost by it: the following
        feed carries the reader's own posts deliberately, so they are still
        the first thing in the tab that shows both.
        """
        raw = self.request.query_params.get("from_following")
        if raw is None:
            return queryset

        wanted = raw.strip().lower()
        if wanted in ("true", "1"):
            return queryset.filter(viewer_follows_author=True)
        if wanted in ("false", "0"):
            return queryset.filter(viewer_follows_author=False).exclude(
                author=self.owner_profile()
            )
        # Refused rather than guessed at. A typo silently returning the
        # opposite half of the feed is the kind of wrong that looks like
        # working software.
        raise ValidationError({"from_following": "Use true or false."})

    def _matching_search(self, queryset):
        """Narrow to posts matching the `search` query, if there is one.

        Applied after the visibility rules rather than beside them. Search must
        only ever be a way of finding what somebody could already see: layering
        it on top means a private post cannot be surfaced by guessing a word in
        it, which is what a single combined filter would risk the first time
        somebody reordered the clauses.

        It reaches inside the snapshot as well as across the top of it. A meal
        is posted as "Meal 1" holding a chicken bowl, so the name on the card
        is the one thing nobody would search for; the food is what they would
        type. Same for a workout named "Push Day" containing an incline press.

        Those two are correlated `Exists` subqueries rather than joins, for the
        reason `visible_posts_for` gives above: a meal with three matching
        foods would come back through a join three times, and the usual repair
        of `.distinct()` corrupts the paginator's count.
        """
        search = (self.request.query_params.get("search") or "").strip()
        search = search.lstrip("@").strip()
        if not search:
            return queryset

        matching_food = PostMealEntry.objects.filter(
            post_meal__post=OuterRef("pk"), name__icontains=search
        )
        matching_exercise = PostWorkoutExercise.objects.filter(
            post_workout__post=OuterRef("pk"), name__icontains=search
        )

        return queryset.annotate(
            searchable_author_name=Concat(
                "author__user__first_name", Value(" "), "author__user__last_name"
            ),
            has_matching_food=Exists(matching_food),
            has_matching_exercise=Exists(matching_exercise),
        ).filter(
            Q(caption__icontains=search)
            | Q(author__user__username__icontains=search)
            | Q(author__user__first_name__icontains=search)
            | Q(author__user__last_name__icontains=search)
            | Q(searchable_author_name__icontains=search)
            | Q(workout__title__icontains=search)
            | Q(meal__name__icontains=search)
            | Q(planner__title__icontains=search)
            | Q(has_matching_food=True)
            | Q(has_matching_exercise=True)
        )

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="cursor",
                type=str,
                location=OpenApiParameter.QUERY,
                description="The position carried by the previous page's `next` link.",
            ),
            OpenApiParameter(
                name="page_size",
                type=int,
                location=OpenApiParameter.QUERY,
                description="How many takes to return, at most 50.",
            ),
            ATTACHMENTS_PARAMETER,
        ],
        responses=PostSerializer(many=True),
        description=(
            "The takes people have posted of this post, newest first: the "
            "ones that answer it directly, and only those the reader may "
            "see. A repost's id stands for the post it passes on."
        ),
    )
    @action(detail=True, methods=["get"], pagination_class=FeedCursorPagination)
    def takes(self, request, pk=None):
        # The post in the URL is found among what the reader may see, so the
        # takes of one they may not are a 404 like the post itself.
        post = self.get_object()
        source = post.repost_of_id or post.pk
        # visible_posts_for decides each take on its own merits: a private
        # take of a public post is its author's alone here too.
        takes = self.get_queryset().filter(source_post_id=source, is_take=True)
        page = self.paginate_queryset(takes)
        return self.get_paginated_response(self.get_serializer(page, many=True).data)

    @extend_schema(
        methods=["POST"],
        request=None,
        responses=PostSerializer,
        description="Like this post.",
    )
    @extend_schema(
        methods=["DELETE"],
        request=None,
        # Keyed by status. A bare serializer on a DELETE is overridden with
        # the 204 drf-spectacular assumes a delete returns, and the contract
        # would then promise an empty body this view does not send.
        responses={200: PostSerializer},
        description="Remove your like. Answers with the post, not 204.",
    )
    @action(detail=True, methods=["post", "delete"])
    def like(self, request, pk=None):
        card = self.get_object()
        post = card.repost_of or card
        profile = self.owner_profile()
        if request.method == "POST":
            # get_or_create rather than create: a second tap, or a retry of a
            # request whose answer was lost, must not be an error.
            _, liked = PostLike.objects.get_or_create(post=post, user=profile)
            if liked:
                notify(post.author, profile, Notification.Kind.LIKE, post=post)
        else:
            PostLike.objects.filter(post=post, user=profile).delete()
        return Response(self._card(card.pk))

    @extend_schema(
        methods=["POST"],
        request=None,
        responses=PostSerializer,
        description=(
            "Say \"I tried this\" about somebody else's post. It is the "
            "reader's own statement and is only ever made by this request: "
            "nothing they track -- a finished workout, a logged meal -- makes "
            "it for them. Saying it twice is not an error."
        ),
    )
    @extend_schema(
        methods=["DELETE"],
        request=None,
        responses={200: PostSerializer},
        description="Take back \"I tried this\". Answers with the post, not 204.",
    )
    @action(detail=True, methods=["post", "delete"])
    def tried(self, request, pk=None):
        post = self.get_object()
        profile = self.owner_profile()
        if request.method == "POST":
            if post.author_id == profile.pk:
                raise ValidationError({"detail": "That is your own post."})
            PostTried.objects.get_or_create(post=post, user=profile)
        else:
            PostTried.objects.filter(post=post, user=profile).delete()
        return Response(self._card(post.pk))

    @extend_schema(
        methods=["POST"],
        request=None,
        responses=PostSerializer,
        description=(
            "Pass this post on to your followers. Reposting a repost passes "
            "on the original, and the original is what comes back."
        ),
    )
    @extend_schema(
        methods=["DELETE"],
        request=None,
        # Keyed by status. A bare serializer on a DELETE is overridden with
        # the 204 drf-spectacular assumes a delete returns, and the contract
        # would then promise an empty body this view does not send.
        responses={200: PostSerializer},
        description="Withdraw your repost. Answers with the post, not 204.",
    )
    @action(detail=True, methods=["post", "delete"])
    def repost(self, request, pk=None):
        post = self.get_object()
        profile = self.owner_profile()
        # A repost of a repost points at the original. Otherwise a chain builds
        # up, and each link has to be walked to find the thing being shown.
        original = post.repost_of or post

        if request.method == "POST":
            _, passed_on = Post.objects.get_or_create(
                author=profile,
                repost_of=original,
                defaults={
                    "kind": Post.Kind.REPOST,
                    # A repost carries no caption of its own. The words on
                    # screen stay the original author's, which is the whole
                    # claim a repost makes.
                    "caption": "",
                    "visibility": Post.Visibility.PUBLIC,
                },
            )
            if passed_on:
                # About the original, not the copy just made: the person being
                # told is its author, and the post they will want to open is
                # the one they wrote.
                notify(
                    original.author,
                    profile,
                    Notification.Kind.REPOST,
                    post=original,
                )
        else:
            Post.objects.filter(
                author=profile,
                repost_of=original,
                kind=Post.Kind.REPOST,
            ).delete()
        return Response(self._card(original.pk))

    @extend_schema(
        request=None,
        responses={
            200: SavedWorkoutResultSerializer,
            201: SavedWorkoutResultSerializer,
        },
        description=(
            "Copy a posted workout into your own workouts. The exercises and "
            "their set counts are taken; weights are not, because a workout "
            "you save is a plan to follow rather than a record of somebody "
            "else's session.\n\n"
            "Saving the same post again does not make a second copy: the one "
            "already saved is returned with already_saved true, and a 200 "
            "rather than a 201, because nothing was created."
        ),
    )
    @action(detail=True, methods=["post"], url_path="save-workout")
    @transaction.atomic
    def save_workout(self, request, pk=None):
        post = self.get_object()
        owner = self.owner_profile()
        # A repost carries nothing of its own; what is being saved is the
        # workout in the post underneath it.
        source = post.repost_of or post
        snapshot = getattr(source, "workout", None)
        if snapshot is None:
            raise ValidationError({"post": "That post is not a workout."})

        exercises = list(snapshot.exercises.all())
        # A run or tennis session is a plan in its own right. An empty
        # strength snapshot, on the other hand, cannot be followed.
        if not exercises and not counts_by_time(snapshot.activity, snapshot.workout_type):
            raise ValidationError(
                {"post": "That workout has no exercises to save."}
            )

        # Serialize the existence check and name selection for this saver.
        # A concurrent save via another card or device returns the same copy.
        RepbaseUser.objects.select_for_update().get(pk=owner.pk)

        # Already saved from this post: hand back what is there. See the note
        # on save_meal -- a second tap is the same request, not a second one.
        existing = WorkoutTemplate.objects.filter(
            owner=owner, source_post=source
        ).first()
        if existing is not None:
            return Response(
                SavedWorkoutResultSerializer(
                    {
                        "workout": existing.pk,
                        "name": existing.name,
                        "exercise_count": existing.workout_exercises.count(),
                        "renamed": False,
                        "already_saved": True,
                    },
                    context=self.get_serializer_context(),
                ).data,
                status=status.HTTP_200_OK,
            )

        activity = snapshot.activity if snapshot.activity in ACTIVITIES else ""
        family = (ACTIVITIES[activity].family if activity else
                  snapshot.workout_type or WorkoutTemplate.WorkoutType.LIFTING)
        # A manual create or rename can claim the suggested name even while
        # social saves are serialized. Retry only a genuine name collision.
        taken = set(WorkoutTemplate.objects.filter(owner=owner).values_list("name", flat=True))
        while True:
            name = self._free_copy_name(taken, snapshot.title, source.author, "Workout")
            try:
                with transaction.atomic():
                    template = WorkoutTemplate.objects.create(
                        owner=owner, name=name, source_post=source,
                        workout_type=family, activity=activity,
                    )
                break
            except IntegrityError:
                if not WorkoutTemplate.objects.filter(owner=owner, name=name).exists():
                    raise
                taken.add(name)

        visible = Exercise.objects.filter(
            Q(created_by__isnull=True) | Q(created_by=owner)
        )
        for order, line in enumerate(exercises, start=1):
            # The exercise `?name=` would hand this reader -- their own,
            # then the shared one, by name and then by alias -- and a new
            # one only when there is none. Shared first, as this was, put
            # the copy's sets beside the reader's own history rather than
            # in it; and a private "Bench Press" per person who saves a
            # workout would fork the exercise that progress and personal
            # records are grouped by.
            exercise = (
                exercises_named(visible, line.name, owner).first()
                or Exercise.objects.create(name=line.name, created_by=owner)
            )
            WorkoutExercise.objects.create(
                workout=template,
                exercise=exercise,
                order=order,
                target_sets=line.set_count or 1,
            )

        return Response(
            SavedWorkoutResultSerializer(
                {
                    "workout": template.pk,
                    "name": name,
                    "exercise_count": len(exercises),
                    "renamed": name != snapshot.title,
                    "already_saved": False,
                },
                context=self.get_serializer_context(),
            ).data,
            status=status.HTTP_201_CREATED,
        )

    @extend_schema(
        methods=["POST"],
        request=None,
        responses={204: None},
        description=(
            "Say you are not interested in this post. It leaves your For You "
            "page at once, and posts like it -- its topics, and to a lesser "
            "degree its author -- are shown less from then on. It stays in "
            "your following feed: this is about recommendations, not about "
            "people you chose to follow. Saying it twice is not an error."
        ),
    )
    @extend_schema(
        methods=["DELETE"],
        request=None,
        responses={204: None},
        description="Take back \"not interested\" on this post.",
    )
    @action(detail=True, methods=["post", "delete"], url_path="not-interested")
    def not_interested(self, request, pk=None):
        return self._feedback(request, PostFeedback.Kind.NOT_INTERESTED)

    @extend_schema(
        methods=["POST"],
        request=None,
        responses={204: None},
        description=(
            "Ask for more posts like this one on your For You page: its topics "
            "and the exercises in it, and to a lesser degree its author, are "
            "shown more from the next page on. Replaces \"not interested\" or "
            "\"fewer like this\" on the same post. Saying it twice is not an "
            "error."
        ),
    )
    @extend_schema(
        methods=["DELETE"],
        request=None,
        responses={204: None},
        description="Take back \"more like this\" on this post. Nothing else is undone.",
    )
    @action(detail=True, methods=["post", "delete"], url_path="more-like-this")
    def more_like_this(self, request, pk=None):
        return self._feedback(request, PostFeedback.Kind.MORE)

    @extend_schema(
        methods=["POST"],
        request=None,
        responses={204: None},
        description=(
            "Ask for fewer posts like this one on your For You page. It leaves "
            "the page at once, and its kind of content -- its topics and the "
            "exercises in it -- is shown less from then on; its author only a "
            "little less, unlike \"not interested\". Replaces \"not "
            "interested\" or \"more like this\" on the same post. Saying it "
            "twice is not an error."
        ),
    )
    @extend_schema(
        methods=["DELETE"],
        request=None,
        responses={204: None},
        description="Take back \"fewer like this\" on this post. Nothing else is undone.",
    )
    @action(detail=True, methods=["post", "delete"], url_path="fewer-like-this")
    def fewer_like_this(self, request, pk=None):
        return self._feedback(request, PostFeedback.Kind.FEWER)

    def _feedback(self, request, kind):
        """One reader's word on one post, of one kind: set, or taken back.

        A reader has at most one word per post, so setting one replaces any
        other, and taking one back leaves a different one alone."""
        post = self.get_object()
        viewer = self.owner_profile()
        if post.author_id == viewer.pk:
            raise ValidationError({"post": "That is your own post."})
        # About a repost, the reader means the thing being passed on.
        target = post.repost_of or post
        if request.method == "POST":
            PostFeedback.objects.update_or_create(
                viewer=viewer, post=target,
                # Counted from when it was last said, which is what it means now.
                defaults={"kind": kind, "created_at": timezone.now()},
            )
        else:
            PostFeedback.objects.filter(viewer=viewer, post=target, kind=kind).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(
        request=ReportPostSerializer,
        responses={201: PostReportResultSerializer, 200: PostReportResultSerializer},
        description=(
            "Report a post for a moderator to look at. The reason comes from a "
            "fixed list so reports can be counted; detail is optional. "
            "Reporting a post you have already reported succeeds with 200 "
            "rather than failing."
        ),
    )
    @action(detail=True, methods=["post"], url_path="report")
    def report(self, request, pk=None):
        post = self.get_object()
        reporter = self.owner_profile()
        # Reporting your own post is not a thing anyone means to do, and the
        # queue it would join is for complaints about other people.
        if post.author_id == reporter.id:
            raise ValidationError({"post": "You cannot report your own post."})

        body = ReportPostSerializer(data=request.data)
        body.is_valid(raise_exception=True)

        _, created = PostReport.objects.get_or_create(
            post=post,
            reporter=reporter,
            reason=body.validated_data["reason"],
            defaults={
                "detail": body.validated_data.get("detail", ""),
            },
        )
        return Response(
            PostReportResultSerializer(
                {
                    "reason": body.validated_data["reason"],
                    "already_reported": not created,
                }
            ).data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )

    @extend_schema(
        request=CookbookDestinationSerializer,
        responses={
            200: SavedMealResultSerializer,
            201: SavedMealResultSerializer,
        },
        description=(
            "Copy a posted meal into your own saved meals. The foods and their "
            "servings are taken whole, so applying it to a day later gives the "
            "same numbers the post showed.\n\n"
            "Saving the same post again does not make a second copy: the one "
            "already saved is returned with already_saved true, and a 200 "
            "rather than a 201, because nothing was created."
        ),
    )
    @action(detail=True, methods=["post"], url_path="save-meal")
    @transaction.atomic
    def save_meal(self, request, pk=None):
        post = self.get_object()
        owner = self.owner_profile()
        from .cookbooks import destination_for, lock_owner, touch
        lock_owner(owner)
        destination = CookbookDestinationSerializer(data=request.data)
        destination.is_valid(raise_exception=True)
        # A repost carries nothing of its own; what is being saved is the meal
        # in the post underneath it.
        source = post.repost_of or post
        snapshot = getattr(source, "meal", None)
        if snapshot is None:
            raise ValidationError({"post": "That post is not a meal."})

        entries = list(snapshot.entries.all())
        if not entries:
            raise ValidationError({"post": "That meal has no food in it to save."})

        # Already saved from this post: hand back what is there.
        #
        # Every tap used to make another copy, each numbered past the last,
        # so a double tap left "Meal 1 (from @them)" and "Meal 1 (from
        # @them) 2" and no way to tell which to keep. Saving twice is not a
        # request for two meals; it is the same request made twice.
        existing = SavedFoodMeal.objects.filter(
            owner=owner, source_post=source
        ).first()
        if existing is not None:
            return Response(
                SavedMealResultSerializer(
                    {
                        "meal": existing.pk,
                        "name": existing.name,
                        "item_count": existing.ingredients.count(),
                        "renamed": False,
                        "already_saved": True,
                    },
                    context=self.get_serializer_context(),
                ).data,
                status=status.HTTP_200_OK,
            )

        cookbook = destination_for(owner, destination.validated_data["cookbook"])
        name = self._free_copy_name(
            set(
                SavedFoodMeal.objects.filter(owner=owner, cookbook=cookbook)
                .values_list("name", flat=True)
            ),
            snapshot.name,
            source.author,
            "Meal",
        )
        with transaction.atomic():
            saved = SavedFoodMeal.objects.create(
                owner=owner,
                cookbook=cookbook,
                name=name,
                source_post=source,
                # The recipe comes with the food. Saving a meal whose author
                # wrote down how they made it and keeping only the ingredient
                # list would be saving the half that needs the other one.
                cooking_instructions=snapshot.cooking_instructions,
            )
            # A straight copy: PostMealEntry mirrors SavedFoodIngredient field
            # for field, per-serving split included, so nothing is recomputed
            # and the saved meal cannot come out to a different total than the
            # card it was taken from.
            SavedFoodIngredient.objects.bulk_create(
                SavedFoodIngredient(
                    saved_meal=saved,
                    name=entry.name,
                    servings=entry.servings,
                    calories=entry.calories,
                    protein_grams=entry.protein_grams,
                    carbohydrate_grams=entry.carbohydrate_grams,
                    fat_grams=entry.fat_grams,
                    position=position,
                    **food_metadata_snapshot(entry),
                )
                for position, entry in enumerate(entries, start=1)
            )

        touch([cookbook.pk])

        return Response(
            SavedMealResultSerializer(
                {
                    "meal": saved.pk,
                    "name": name,
                    "item_count": len(entries),
                    "renamed": name != snapshot.name,
                    "already_saved": False,
                },
                context=self.get_serializer_context(),
            ).data,
            status=status.HTTP_201_CREATED,
        )

    @extend_schema(responses={200: PublishedCookbookSerializer})
    @action(detail=True, methods=["get"], url_path="cookbook")
    def cookbook(self, request, pk=None):
        post = self.get_object()
        source = post.repost_of or post
        snapshot = getattr(source, "cookbook", None)
        if snapshot is None:
            raise NotFound("This post has no cookbook.")
        return Response(PublishedCookbookSerializer(snapshot).data)

    @extend_schema(request=None, responses={200: CookbookSerializer, 201: CookbookSerializer})
    @action(detail=True, methods=["post"], url_path="save-cookbook")
    def save_cookbook(self, request, pk=None):
        from .cookbook_publication import save_publication
        from .models import Cookbook
        post = self.get_object()
        source = post.repost_of or post
        if getattr(source, "cookbook", None) is None:
            raise NotFound("This post has no cookbook.")
        cookbook, created = save_publication(self.owner_profile(), source)
        cookbook = Cookbook.objects.annotate(recipe_count=Count("recipes")).get(pk=cookbook.pk)
        return Response(CookbookSerializer(cookbook).data,
                        status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)

    @staticmethod
    def _free_copy_name(taken, title, author, fallback):
        """A name this user does not already have.

        Workouts are unique by name per user, recipes within their cookbook, so saving
        somebody's "Push Day" -- or their "Meal 1", which everyone has -- when
        you have your own would either fail or quietly hand back yours.
        Neither is what was asked for, so the copy is named after who it came
        from, and numbered after that.

        One rule for both, because the awkward part is the numbering and two
        copies of it would drift.
        """
        base = (title or fallback).strip() or fallback
        if base not in taken:
            return base

        credit = f" (from @{author.user.username})"
        from_author = (base[:max(1, 150 - len(credit))] + credit)[:150]
        if from_author not in taken:
            return from_author

        for suffix in range(2, 100):
            tail = f" {suffix}"
            numbered = from_author[:150 - len(tail)] + tail
            if numbered not in taken:
                return numbered
        raise ValidationError({"post": "You already have too many copies of that."})

    @extend_schema(
        methods=["POST"],
        request={
            "video/mp4": OpenApiTypes.BINARY,
            "video/quicktime": OpenApiTypes.BINARY,
        },
        responses={200: PostSerializer},
        description=(
            "Attach a clip to your own post, replacing any clip already on "
            "it. Send the file itself as the request body with a video "
            "Content-Type -- not base64, not multipart.\n\n"
            "Accepted: MP4 or QuickTime with H.264 or HEVC video, within the "
            "server's size, length and dimension limits. What the file is, "
            "and how it is stored, is read from its bytes; the Content-Type "
            "only has to say it is a video. Location and device metadata are "
            "removed before the clip is stored.\n\n"
            "Where moderation is on, a new clip waits for review: the "
            "response shows it to you with status `pending`, and nobody else "
            "sees it until a moderator approves it.\n\n"
            "Refusals: 400 with a sentence under `video`; 413 when the file is "
            "too large; 415 for a Content-Type that is not a video."
        ),
    )
    @extend_schema(
        methods=["DELETE"],
        request=None,
        # Keyed by status, for the reason the like and repost DELETEs are: a
        # bare serializer on a DELETE becomes a documented 204.
        responses={200: PostSerializer},
        description="Remove the clip from your post. Answers with the post.",
    )
    @action(detail=True, methods=["post", "delete"], parser_classes=[VideoUploadParser])
    def video(self, request, pk=None):
        post = self.get_object()
        if post.kind == Post.Kind.REPOST:
            raise ValidationError(
                {"video": "A repost shows somebody else's post and cannot carry a clip of its own."}
            )
        if request.method == "DELETE":
            remove_video(post)
            return Response(self._card(post.pk))

        if settings.VIDEO_PIPELINE_ENABLED and settings.VIDEO_STORAGE_BACKEND != 'local':
            raise ValidationError({'video': 'Use direct video-upload initiation and completion endpoints.'})

        received = request.data
        if not isinstance(received, ReceivedVideo):
            raise ValidationError(
                {"video": "Send the video file as the request body, with a video Content-Type."}
            )
        consent = None
        if settings.MEDIA_SCREENING_ENABLED:
            from .media_screening_jobs import submission_consent
            consent = submission_consent(request)
        try:
            if settings.VIDEO_PIPELINE_ENABLED:
                from .video_pipeline import queue_local
                queue_local(post, received, consent_version=consent)
            else:
                attach_video(post, received, consent_version=consent)
        except PublicationMediaError:
            raise ServiceUnavailable(
                "Your video was not saved because storage is unavailable. Please retry."
            )
        return Response(self._card(post.pk))

    def _card(self, pk):
        """The post read back with its counts, as the feed would send it."""
        profile = self.owner_profile()
        visible = visible_posts_for(profile, Post.objects.all()).values('pk')
        # Authors can read their submission status before publication. Other
        # readers still need normal feed visibility after a like or repost.
        cards = annotate_social_counts(profile, posts_for_cards()).filter(
            Q(author=profile) | Q(pk__in=visible)
        )
        post = get_object_or_404(cards, pk=pk)
        return self.get_serializer(post).data

    def create(self, request, *args, **kwargs):
        payload = CreatePostSerializer(
            data=request.data,
            context=self.get_serializer_context(),
        )
        payload.is_valid(raise_exception=True)
        author = self.owner_profile()
        kind = payload.validated_data["kind"]
        # A media post is made from nothing recorded; the serializer has
        # already refused a source_id on one and required it on the rest.
        source = (
            None if kind == Post.Kind.MEDIA
            else source_for(author, kind, payload.validated_data["source_id"])
        )
        # What it is a take of and what it is set to, resolved and refused
        # here for the reason the source above is: before anything is
        # reviewed, stored or written.
        publication = {
            "reuse_permission": payload.validated_data.get(
                "reuse_permission", Post.Reuse.EVERYONE
            ),
            "prompt": payload.validated_data.get("prompt", ""),
            "language": payload.validated_data.get("language", ""),
            "topics": payload.validated_data.get("topics", []),
        }
        # Released a part at a time (`core.rollout`). Refused in the words of
        # a field error, so an app that offered the button says why.
        if payload.validated_data.get("source_post_id") is not None and not rollout.enabled("takes", author):
            raise ValidationError({"source_post_id": "Takes are not available on this account yet."})
        if payload.validated_data.get("sound_id") is not None and not rollout.enabled("sounds", author):
            raise ValidationError({"sound_id": "Sounds are not available on this account yet."})
        if payload.validated_data.get("source_post_id") is not None:
            publication.update(lineage_from(
                take_source_for(author, payload.validated_data["source_post_id"])
            ))
        if payload.validated_data.get("sound_id") is not None:
            publication["sound"] = sound_for(author, payload.validated_data["sound_id"])
        decoded = payload.validated_data.get("decoded_image")
        extension = payload.validated_data.get("image_extension", ".jpg")
        if settings.MEDIA_SCREENING_ENABLED and decoded:
            from .media_screening_jobs import submission_consent
            submission_consent(request)
        # One call, covering everything that will be published -- the caption,
        # the photo, and the user-written text the snapshot will carry -- and
        # made before any transaction is open. This used to be two: the
        # caption and photo during validation, and the assembled card again
        # from inside the publication transaction, where a provider round trip
        # held row locks for as long as it took.
        check_public_content(
            {
                "caption": payload.validated_data.get("caption", ""),
                "cooking_instructions": payload.validated_data.get("cooking_instructions", ""),
                "source": public_text_for_source(source, kind) if source else {},
            },
            image=None if settings.MEDIA_SCREENING_ENABLED else decoded,
            request=request,
        )
        try:
            with publication_media(decoded, extension) as media:
                return self._publish_post(payload, media, source, publication)
        except PublicationMediaError:
            raise ServiceUnavailable("Your post was not published because its photo could not be saved. Please retry.")
        except IntegrityError:
            # The post being answered, or the sound, was deleted between the
            # check above and the write. Asked again, each now gives its own
            # refusal; anything else was not about them and is not swallowed.
            if payload.validated_data.get("source_post_id") is not None:
                take_source_for(author, payload.validated_data["source_post_id"])
            if payload.validated_data.get("sound_id") is not None:
                sound_for(author, payload.validated_data["sound_id"])
            raise

    def _publish_post(self, payload, media, source, publication):
        author = self.owner_profile()
        kind = payload.validated_data["kind"]
        post = create_post_from_source(
            author,
            kind,
            source,
            payload.validated_data.get("caption", ""),
            payload.validated_data.get("visibility", Post.Visibility.PUBLIC),
            payload.validated_data.get("shows_weights", True),
            # Ignored for anything but a meal, where the snapshot keeps it.
            cooking_instructions=payload.validated_data.get(
                "cooking_instructions", ""
            ),
            publication=publication,
        )
        for field, name in media.items():
            setattr(post, field, name)
        if media:
            post.save(update_fields=list(media))
            if settings.MEDIA_SCREENING_ENABLED:
                from .media_screening_jobs import enqueue, submission_consent
                enqueue(post.pk, consent_version=submission_consent(self.request),
                        threshold=settings.MEDIA_SCREENING_THRESHOLD)
        # Read back through the list queryset so the card returned from a create
        # is assembled by the code that assembles the card in the feed, rather
        # than by a second path that can disagree with it.
        data = self._card(post.pk)
        return Response(data, status=status.HTTP_201_CREATED)

    def partial_update(self, request, *args, **kwargs):
        post = self.get_object()
        payload = UpdatePostSerializer(data=request.data, partial=True, context={"request": request})
        payload.is_valid(raise_exception=True)
        consent = None
        if settings.MEDIA_SCREENING_ENABLED and 'caption' in payload.validated_data:
            from .media_screening_jobs import submission_consent
            consent = submission_consent(request)
        with transaction.atomic():
            post = Post.objects.select_for_update().get(pk=post.pk, author=self.owner_profile())
            for field, value in payload.validated_data.items():
                setattr(post, field, value)
            post.save(update_fields=[*payload.validated_data, "updated_at"])
            if "caption" in payload.validated_data:
                write_hashtags(post)
            if consent and (post.image or getattr(post, 'video', None)):
                from .media_screening_jobs import enqueue
                enqueue(post.pk, consent_version=consent, threshold=settings.MEDIA_SCREENING_THRESHOLD)
                post.refresh_from_db()
        return Response(self.get_serializer(post).data)


@extend_schema_view(
    list=extend_schema(
        parameters=[
            OpenApiParameter(
                name="cursor",
                type=str,
                location=OpenApiParameter.QUERY,
                description=(
                    "The position carried by the previous page's `next` link. "
                    "Absent means start at the newest post."
                ),
            ),
            OpenApiParameter(
                name="page_size",
                type=int,
                location=OpenApiParameter.QUERY,
                description=(
                    "How many posts to return, at most 50. Asking for more is "
                    "refused rather than reduced, so a page is always the size "
                    "it was asked for."
                ),
            ),
            ATTACHMENTS_PARAMETER,
        ]
    )
)
class FeedViewSet(AttachmentDetailMixin, OwnedViewSetMixin, mixins.ListModelMixin, viewsets.GenericViewSet):
    """What the people you follow have posted, newest first.

    Fanned out on read: a page is one indexed walk over the posts of everyone
    the reader follows. Fanning out on write would mean a row per follower per
    post, nearly all of them never looked at, and a second copy of the
    visibility rules to keep in step with this one.

    The reader's own posts are in it, minus the private ones. Posting and being
    returned to a feed that does not contain what you just posted reads as a
    failure, and this is the cheapest confirmation the app can give; a private
    post is one deliberately held back, so it stays on the profile list where it
    was put and out of the stream that exists to be shared.
    """

    queryset = posts_for_cards()
    serializer_class = PostSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = FeedCursorPagination
    owner_lookup = "author"

    def get_queryset(self):
        profile = self.owner_profile()
        queryset = annotate_social_counts(
            profile, visible_posts_for(profile, self.cards())
        )
        # visible_posts_for has already annotated the follow test, so narrowing
        # to the people being followed reuses that subquery instead of asking
        # the follow table the same question twice.
        return queryset.filter(
            Q(viewer_follows_author=True)
            | (Q(author=profile) & ~Q(visibility=Post.Visibility.PRIVATE))
        )


@extend_schema_view(
    create=extend_schema(parameters=[MODERATION_CONSENT_PARAMETER]),
    partial_update=extend_schema(parameters=[MODERATION_CONSENT_PARAMETER]),
)
class PostCommentViewSet(ThrottleByActionMixin, OwnedViewSetMixin, viewsets.ModelViewSet):
    """Comments on a post.

    Reading is governed by the post, not by the comment: if you may see the
    post you may read what people said about it, and if you may not, its
    comments are a 404 for the same reason the post is. Writing and deleting
    belong to the comment's own author.
    """

    queryset = PostComment.objects.all()
    serializer_class = PostCommentSerializer
    permission_classes = [IsAuthenticated]
    # Comments had no limit beyond the per-user ceiling, which let one account
    # put twelve hundred replies under somebody's post in an hour.
    action_throttle_scopes = {
        "create": "comment",
        "partial_update": "comment",
        "report": "report",
    }
    owner_lookup = "author"
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]

    def get_queryset(self):
        profile = self.owner_profile()
        if self.action == "destroy":
            # A 404 rather than a 403 on someone else's comment, matching how
            # posts scope editing: it was never in the set. Taking your own
            # words back is always allowed, block or no block.
            return PostComment.objects.filter(author=profile)
        if self.action == "partial_update":
            # Editing is saying something again, so it needs what saying it
            # needed: a post, and a comment being replied to, that the author
            # can still see. Without this, somebody blocked by a post's author
            # could rewrite their old comments under it -- invisible to the
            # person who blocked them, in front of everyone else.
            return PostComment.objects.filter(
                author=profile,
                post__in=visible_posts_for(profile, Post.objects.all()),
            ).filter(
                Q(parent__isnull=True)
                | Q(parent__in=visible_comments_for(profile, PostComment.objects.all()))
            )

        readable = visible_posts_for(profile, Post.objects.all())
        queryset = (
            visible_comments_for(profile, PostComment.objects.filter(post__in=readable))
            .select_related("author", "author__user")
            .prefetch_related(
                Prefetch(
                    "replies",
                    queryset=visible_comments_for(profile, PostComment.objects.all()).select_related(
                        "author", "author__user"
                    ),
                )
            )
        )
        post = id_param(self.request, "post")
        if post:
            queryset = queryset.filter(post_id=post)
        if self.action == "list":
            # Top level only. The replies come nested inside their parent, and
            # returning them again beside it would show every reply twice.
            queryset = queryset.filter(parent__isnull=True)
        return queryset

    @extend_schema(parameters=[
        OpenApiParameter(
            name="post",
            type=int,
            location=OpenApiParameter.QUERY,
            description="Only comments on this post.",
        )
    ])
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    def perform_create(self, serializer):
        profile = self.owner_profile()
        post = serializer.validated_data.get("post")
        # Commenting on a post you cannot see would tell you it exists.
        if not visible_posts_for(profile, Post.objects.all()).filter(
            pk=getattr(post, "pk", None)
        ).exists():
            raise NotFound("No such post.")
        parent = serializer.validated_data.get('parent')
        if parent is not None and not visible_comments_for(
                profile, PostComment.objects.filter(pk=parent.pk)).exists():
            raise NotFound('No such comment.')
        comment = serializer.save(author=profile)

        notify(
            post.author, profile, Notification.Kind.COMMENT,
            post=post, comment=comment,
        )
        # A reply reaches the person being replied to as well as the person
        # whose post it is. Without this the only one told about an answer to
        # their comment is somebody else.
        parent = comment.parent
        if parent is not None and parent.author_id != post.author_id:
            notify(
                parent.author, profile, Notification.Kind.COMMENT,
                post=post, comment=comment,
            )

    @extend_schema(request=ReportPostSerializer, responses={200: PostReportResultSerializer, 201: PostReportResultSerializer})
    @action(detail=True, methods=['post'], url_path='report')
    def report(self, request, pk=None):
        comment = self.get_object()
        reporter = self.owner_profile()
        if comment.author_id == reporter.pk:
            raise ValidationError('You cannot report your own comment.')
        body = ReportPostSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        # Do not moderate a report: quoting abuse must not prevent reporting it.
        report, created = CommentReport.objects.get_or_create(comment=comment, reporter=reporter,
            defaults={'reason': body.validated_data['reason'], 'detail': body.validated_data.get('detail', '')})
        return Response({'reason': report.reason, 'already_reported': not created}, status=201 if created else 200)


class NotificationViewSet(
    mixins.ListModelMixin,
    viewsets.GenericViewSet,
):
    """What has happened to you, newest first.

    Read here rather than delivered: nothing in these builds can push, so the
    page asks when it opens. Read-only apart from marking them seen, because
    a notification is a record of something somebody else did and there is
    nothing about it for its recipient to edit.
    """

    serializer_class = NotificationSerializer
    permission_classes = [IsAuthenticated]
    queryset = Notification.objects.select_related(
        "actor", "actor__user", "comment"
    )

    def get_queryset(self):
        viewer = profile_for(self.request.user)
        visible_posts = visible_posts_for(viewer, Post.objects.all()).values("pk")
        return without_blocked_authors(viewer, super().get_queryset().filter(recipient=viewer), 'actor').exclude(
            comment__is_hidden=True).exclude(comment__parent__is_hidden=True).exclude(
                Q(post__is_hidden=True) & ~Q(kind=Notification.Kind.MODERATION_REJECTED)).filter(
            actor__user__is_active=True).filter(
                Q(post__isnull=True) | Q(post_id__in=visible_posts)
                | Q(kind=Notification.Kind.MODERATION_REJECTED)
            ).filter(
                # Internal/legacy rows must not quote a different post's
                # comment, or evade post visibility with a missing post ID.
                Q(comment__isnull=True) | Q(comment__post_id=models.F("post_id"))
            )

    def list(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())
        page = self.paginate_queryset(queryset)
        rows = list(page if page is not None else queryset)
        ids = {row.post_id for row in rows if row.post_id is not None
               and row.kind != Notification.Kind.MODERATION_REJECTED}
        # Re-check visibility while fetching previews, after selecting this
        # page. Nothing is fetched/signed merely because a notification holds
        # a post ID. Reposts' originals pass the same visibility helper.
        preview_posts = visible_posts_for(
            profile_for(request.user), Post.objects.filter(pk__in=ids)
        ).select_related(
            "workout", "meal", "planner", "video", "repost_of",
            "repost_of__workout", "repost_of__meal", "repost_of__planner",
            "repost_of__video",
        )
        context = self.get_serializer_context()
        context["notification_preview_posts"] = {post.id: post for post in preview_posts}
        # If a post was removed/restricted between the page read and preview
        # read, suppress its ordinary event too, including quoted comments.
        # A previously computed paginator count may be briefly conservative;
        # it must never justify returning newly restricted content.
        rows = [row for row in rows if row.post_id is None
                or row.kind == Notification.Kind.MODERATION_REJECTED
                or row.post_id in context["notification_preview_posts"]]
        serializer = self.get_serializer(rows, many=True, context=context)
        return self.get_paginated_response(serializer.data) if page is not None else Response(serializer.data)

    @extend_schema(
        request=None,
        responses={200: UnreadCountSerializer},
        description="How many notifications have not been seen yet.",
    )
    @action(detail=False, methods=["get"], url_path="unread-count", pagination_class=None)
    def unread_count(self, request):
        return Response(
            UnreadCountSerializer(
                {"unread": self.get_queryset().filter(read_at__isnull=True).count()}
            ).data
        )

    @extend_schema(
        request=NotificationReadSerializer,
        responses={200: UnreadCountSerializer},
        description=(
            "Mark supplied notification IDs as seen (at most 500). An empty ids "
            "list changes nothing; omitting ids preserves legacy mark-all behavior. "
            "Only the authenticated recipient's currently visible rows are changed. "
            "Returns the actual remaining unread count. Clients must see "
            "supports_scoped_read=true in a list response before sending ids."
        ),
    )
    @action(detail=False, methods=["post"], url_path="read", pagination_class=None)
    def mark_read(self, request):
        body = NotificationReadSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        unread = self.get_queryset().filter(read_at__isnull=True)
        if "ids" in body.validated_data:
            unread = unread.filter(pk__in=body.validated_data["ids"])
        unread.update(
            read_at=timezone.now()
        )
        return Response(UnreadCountSerializer({
            "unread": self.get_queryset().filter(read_at__isnull=True).count()
        }).data)


class FollowRequestViewSet(
    mixins.ListModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    """The requests waiting on you, and the two answers to them.

    Only ever the ones pointed at the person asking. A request somebody else
    sent to somebody else is not theirs to read, approve or refuse, and
    scoping the queryset is what makes that a 404 rather than a check that
    could be forgotten in one of the three places below.

    Declining is a DELETE because that is what it does: the row goes, and
    nothing records that it was ever refused. The alternative is keeping a
    refusal on file, which is a note about somebody that they cannot see and
    did not agree to.
    """

    serializer_class = FollowRequestSerializer
    permission_classes = [IsAuthenticated]
    queryset = FollowRequest.objects.select_related(
        "requester", "requester__user"
    )

    def get_queryset(self):
        # Never one from across a block, nor from a suspended account. Making a
        # block now deletes the request, but rows from before that still exist,
        # and approving one would follow straight through the block.
        viewer = profile_for(self.request.user)
        return without_blocked_authors(
            viewer, super().get_queryset().filter(target=viewer), "requester"
        ).filter(requester__user__is_active=True)

    def perform_destroy(self, instance):
        # Declining answers the question too, so its line goes the same way an
        # approval's does.
        Notification.objects.filter(
            recipient=instance.target,
            actor=instance.requester,
            kind=Notification.Kind.FOLLOW_REQUEST,
        ).delete()
        instance.delete()

    @extend_schema(
        request=None,
        responses={204: None},
        description=(
            "Let this person follow you. The request becomes a follow and "
            "stops being a request."
        ),
    )
    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        pending = self.get_object()
        with transaction.atomic():
            Follow.objects.get_or_create(
                follower=pending.requester, following=pending.target
            )
            # The question has been answered, so the line offering to answer
            # it goes. Leaving it would ask again every time the page opened.
            Notification.objects.filter(
                recipient=pending.target,
                actor=pending.requester,
                kind=Notification.Kind.FOLLOW_REQUEST,
            ).delete()
            # And the asker is told, which nothing else would do. Their end of
            # this has said "Requested" since they tapped, and without a line
            # here it would keep saying it until they thought to look again.
            notify(
                pending.requester,
                pending.target,
                Notification.Kind.FOLLOW_APPROVED,
            )
            pending.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class BlockViewSet(
    OwnedViewSetMixin,
    mixins.CreateModelMixin,
    mixins.ListModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    """People this user has blocked.

    No update endpoint, for the reason a recurrence has none: there is nothing
    inside a block to change. Lifting one is a delete, and blocking the same
    person again is a new row with a new date, which is what actually happened.

    Only blocks the requester made are listed. Who has blocked you is not
    something this API answers, and a list would answer it.
    """

    queryset = Block.objects.select_related(
        "blocked__user", "blocked__gym"
    ).prefetch_related("blocked__disciplines")
    serializer_class = BlockSerializer
    permission_classes = [IsAuthenticated]
    owner_lookup = "blocker"

    def get_queryset(self):
        return self.scope_to_owner(super().get_queryset())

    def perform_create(self, serializer):
        """Make the block and drop whatever following existed either way.

        Both halves in one transaction: a block stored while the follow it was
        supposed to remove survives leaves the blocked person on the blocker's
        follower list and still able to be followed back, which is the state
        this feature exists to make impossible.

        Blocking yourself and blocking someone twice are refused by
        `BlockSerializer`, which has already run by the time this is called, and
        the database constraints stand behind both. Repeating either test here
        would only add a branch that can never be taken.
        """
        blocker = self.owner_profile()
        blocked = serializer.validated_data["blocked"]
        with transaction.atomic():
            serializer.save(blocker=blocker)
            Follow.objects.filter(
                Q(follower=blocker, following=blocked)
                | Q(follower=blocked, following=blocker)
            ).delete()
            # A request waiting either way goes too. Left behind, it kept the
            # blocked person in the blocker's requests, where approving it --
            # or opening the profile, which grants every waiting request --
            # made the follow this block had just removed.
            FollowRequest.objects.filter(
                Q(requester=blocker, target=blocked)
                | Q(requester=blocked, target=blocker)
            ).delete()
            Notification.objects.filter(
                Q(recipient=blocker, actor=blocked) | Q(recipient=blocked, actor=blocker),
                kind=Notification.Kind.FOLLOW_REQUEST,
            ).delete()


class DailyStepCountViewSet(
    OwnedViewSetMixin,
    mixins.ListModelMixin,
    viewsets.GenericViewSet,
):
    """Steps as Health reported them. Read here, written only by ``record``."""

    queryset = DailyStepCount.objects.select_related("owner")
    serializer_class = DailyStepCountSerializer
    permission_classes = [IsAuthenticated]

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="since",
                type=OpenApiTypes.DATE,
                location=OpenApiParameter.QUERY,
                description=(
                    "Only days on or after this date. Without it every day "
                    "ever recorded comes back, which grows without bound."
                ),
            )
        ]
    )
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    def get_queryset(self):
        queryset = self.scope_to_owner(super().get_queryset())
        since = date_param(self.request, "since")
        if since:
            queryset = queryset.filter(day__gte=since)
        return queryset

    @extend_schema(
        request=DailyStepCountRecordSerializer,
        # 204, not the stored rows. The rows would come back wrapped in the
        # pagination envelope this view declares, which would be a lie: the
        # action returns everything it touched in one response and paginates
        # nothing. The client re-reads through `list` regardless.
        responses={204: None},
    )
    @action(detail=False, methods=["post"])
    def record(self, request):
        """Store a batch of days, replacing any already held for those days.

        Health is the source of truth for steps, so a day arriving again
        overwrites rather than adds. Anything else would double a total every
        time the app reopened.
        """
        payload = DailyStepCountRecordSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        owner = self.owner_profile()
        days = payload.validated_data["days"]

        with transaction.atomic():
            lock_health_owner(owner)
            require_health_connection(owner)
            for entry in days:
                DailyStepCount.objects.update_or_create(
                    owner=owner,
                    day=entry["day"],
                    defaults={"steps": entry["steps"]},
                )

        return Response(status=status.HTTP_204_NO_CONTENT)


class HealthWorkoutImportView(APIView):
    """Takes workouts Apple Health holds and keeps the ones Repbase does not.

    The device sends everything Health reported for the window; deciding what
    is already known happens here, where the sessions are, rather than on the
    device, which would have to download its own history to find out.
    """

    permission_classes = [IsAuthenticated]
    throttle_scope = "health_import"

    @extend_schema(
        request=HealthWorkoutImportSerializer,
        responses=HealthImportResultSerializer,
    )
    def post(self, request):
        payload = HealthWorkoutImportSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        owner = profile_for(request.user)
        incoming = payload.validated_data["workouts"]

        return Response(HealthImportResultSerializer(import_health_workouts(owner, incoming)).data)


class GearViewSet(OwnedViewSetMixin, viewsets.ModelViewSet):
    """Shoes and bikes, and how far each has been.

    Mileage is summed here rather than counted on the device: it is a property
    of every session the gear was used for, and only the server has them all.
    """

    queryset = Gear.objects.select_related("owner")
    serializer_class = GearSerializer
    permission_classes = [IsAuthenticated]

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="kind",
                type=str,
                location=OpenApiParameter.QUERY,
                description="Only shoes, or only bikes.",
                enum=["shoe", "bike"],
            ),
            OpenApiParameter(
                name="include_retired",
                type=bool,
                location=OpenApiParameter.QUERY,
                description=(
                    "Retired gear is left out unless this is true, so the "
                    "picker offers only what is still in use."
                ),
            ),
        ]
    )
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    def gear_with_totals(self):
        return self.scope_to_owner(super().get_queryset()).annotate(
            recorded_distance_total=Coalesce(
                Sum("sessions__recorded_distance_km"),
                Decimal("0"),
            ),
            recorded_session_count=Count("sessions", distinct=True),
            # The most recent session it was attached to. Preselecting the
            # last thing worn beats preselecting a flag the user set once and
            # forgot, and it costs nothing extra: the join is already here.
            last_used_at=Max("sessions__started_at"),
        )

    def get_queryset(self):
        queryset = self.gear_with_totals()
        kind = self.request.query_params.get("kind")
        if kind in Gear.Kind.values:
            queryset = queryset.filter(kind=kind)

        if self.request.query_params.get("include_retired") not in ("true", "1"):
            queryset = queryset.filter(retired_at__isnull=True)

        # Ordered explicitly. Annotating drops the model's Meta ordering, and
        # an unordered queryset makes paging non-deterministic: the same row
        # can appear on two pages or on none.
        return queryset.order_by("kind", "name", "pk")

    def perform_create(self, serializer):
        self._save_default_gear(serializer)

    def perform_update(self, serializer):
        self._save_default_gear(serializer)

    def _save_default_gear(self, serializer):
        # Lock the account, including when there are no gear rows yet. All
        # default switches for this owner serialize; other owners do not wait.
        with transaction.atomic():
            owner = RepbaseUser.objects.select_for_update().get(pk=self.owner_profile().pk)
            if serializer.instance is not None:
                # The instance was read before waiting for the lock. Refresh it
                # so an unrelated partial edit cannot resurrect an old default.
                serializer.instance = get_object_or_404(
                    Gear.objects.select_for_update(), pk=serializer.instance.pk, owner=owner,
                )
            current = serializer.instance
            desired = serializer.validated_data.get('is_default', getattr(current, 'is_default', False))
            kind = serializer.validated_data.get('kind', getattr(current, 'kind', None))
            if desired:
                others = Gear.objects.filter(owner=owner, kind=kind, is_default=True)
                if current is not None:
                    others = others.exclude(pk=current.pk)
                others.update(is_default=False)
            # A failed save rolls back the previous default as well.
            saved = serializer.save(owner=owner)
            # The raw locked row lacks mileage/count/last-used annotations.
            # Include retired gear too: retiring it must still return its totals.
            serializer.instance = self.gear_with_totals().get(pk=saved.pk)


class TrainingStatsView(APIView):
    """Totals, streaks and the six-week trend.

    Counted here rather than on the device. The device used to page every
    session it had ever recorded in order to reduce them, which is a growing
    download for a handful of integers, and it meant two clients could
    disagree about the same history.
    """

    permission_classes = [IsAuthenticated]

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="today",
                type=OpenApiTypes.DATE,
                location=OpenApiParameter.QUERY,
                description=(
                    "The device's own date. Week and month boundaries are cut "
                    "against this rather than the server's clock, so the "
                    "figures match the calendar the user is looking at."
                ),
            )
        ],
        responses=TrainingStatsSerializer,
    )
    def get(self, request):
        owner = profile_for(request.user)
        today = date_param(request, "today") or today_for(owner)

        # Only what the reduction needs. Reading whole session objects here
        # would repeat, on the server, the mistake this endpoint exists to fix.
        rows = (
            WorkoutSession.objects.filter(
                repbase_user=owner,
                status=WorkoutSession.Status.COMPLETED,
            )
            .annotate(
                logged_sets=Count(
                    "session_exercises__sets",
                    filter=Q(session_exercises__sets__weight_kg__isnull=False)
                    | Q(session_exercises__sets__reps__isnull=False),
                    distinct=True,
                )
            )
            .values(
                "workout__name",
                "workout__workout_type",
                "workout__activity",
                "started_at",
                "ended_at",
                "recorded_distance_km",
                "manual_distance_km",
                "logged_sets",
                "health_summary__duration_seconds",
            )
        )

        # One workout trained on one day, however many sessions that took.
        # Counting sessions made starting Tuesday's workout six times read as
        # six workouts, which is what it once did.
        days = set()
        for row in rows:
            performed = row["ended_at"] or row["started_at"]
            if performed is None:
                continue

            # What a session must show depends on its activity; see
            # core.activities and performed_sessions, which asks the same
            # question in SQL. A run or a tennis match logs no sets, so it
            # counts on distance when there is one and on the time it took
            # when there is not -- a treadmill run still happened. A strength
            # session, and one whose workout was deleted, counts on its sets.
            started, ended = row["started_at"], row["ended_at"]
            trained = session_trained(
                activity=row["workout__activity"],
                workout_type=row["workout__workout_type"],
                logged_sets=row["logged_sets"],
                duration_seconds=(ended - started).total_seconds() if started and ended else 0,
                distances=(row["recorded_distance_km"], row["manual_distance_km"]),
            )

            if trained or (row["health_summary__duration_seconds"] or 0) > 0:
                days.add((row["workout__name"], timezone.localtime(performed).date()))

        week_of = {}
        for _, day in days:
            start = week_start_for(day)
            week_of[start] = week_of.get(start, 0) + 1

        this_week = week_start_for(today)
        active_weeks = set(week_of)

        # The streak may run up to last week without this week having started.
        cursor = this_week if this_week in active_weeks else this_week - timedelta(days=7)
        current_streak = 0
        while cursor in active_weeks:
            current_streak += 1
            cursor -= timedelta(days=7)

        best_streak = 0
        run = 0
        previous = None
        for start in sorted(active_weeks):
            run = run + 1 if previous is not None and (start - previous).days == 7 else 1
            best_streak = max(best_streak, run)
            previous = start

        six_weeks = [
            week_of.get(this_week - timedelta(days=7 * offset), 0)
            for offset in reversed(range(6))
        ]

        return Response(
            TrainingStatsSerializer(
                {
                    "total_workouts": len(days),
                    "completed_this_week": week_of.get(this_week, 0),
                    "completed_this_month": sum(
                        1
                        for _, day in days
                        if day.year == today.year and day.month == today.month
                    ),
                    "current_streak_weeks": current_streak,
                    "best_streak_weeks": best_streak,
                    "six_week_counts": six_weeks,
                    "weekly_goal": _weekly_goal(owner, this_week),
                }
            ).data
        )


class ClearScheduleView(APIView):
    """Empties the schedule completely, so somebody can start again.

    Every planned day goes, past ones included. A plan somebody has thrown
    away should not leave a half-followed week sitting behind them in the
    calendar; starting from scratch means an empty one.

    What was actually trained is untouched, and cannot be reached from here.
    A logged workout is a WorkoutSession, which carries no link to the
    schedule row that planned it -- so history, streaks and totals all survive
    this, and a day trained without ever being planned was never in this
    table to begin with.

    Offered only while no rotation is running. A rotation is the thing that
    fills the calendar, so with one in force this would delete days it would
    immediately write back -- and the way to change what a rotation puts down
    is to change the rotation.
    """

    permission_classes = [IsAuthenticated]

    @extend_schema(
        request=None,
        responses={200: ClearScheduleResultSerializer},
        description=(
            "Remove every planned workout, past days included. Workouts "
            "already logged are untouched -- training is recorded separately "
            "from the plan. Refused while a rotation is running, because a "
            "rotation owns the calendar it fills."
        ),
    )
    def post(self, request):
        owner = profile_for(request.user)

        if WorkoutCycle.objects.filter(
            owner=owner, effective_until__isnull=True
        ).exists():
            raise ValidationError(
                {
                    "schedule": (
                        "A rotation is filling your schedule. Change or stop "
                        "the rotation instead."
                    )
                }
            )

        cleared = clear_whole_schedule(owner)
        return Response(ClearScheduleResultSerializer({"cleared": cleared}).data)


def clear_schedule_from(owner, day):
    """Removes every planned workout on or after `day`. Returns how many.

    Only forward. What is behind is either trained or missed, and both are a
    record rather than a plan -- rewriting them would be rewriting history.
    """
    rows = WorkoutSchedule.objects.filter(owner=owner, scheduled_date__gte=day)
    return delete_schedule_rows(rows)


def clear_whole_schedule(owner):
    """Removes every planned workout, whatever its date. Returns how many.

    Unlike `clear_schedule_from`, this reaches backwards as well. The two are
    deliberately separate: a rotation handover only ever takes the calendar
    from the day it starts, because the weeks before it still belong to the
    rotation running until then.

    Training is not touched and cannot be -- a WorkoutSession stands on its
    own, with no foreign key to the schedule row that planned it.
    """
    rows = WorkoutSchedule.objects.filter(owner=owner)
    return delete_schedule_rows(rows)


@extend_schema_view(
    list=extend_schema(
        parameters=[
            OpenApiParameter(
                name="include_ended",
                type=bool,
                location=OpenApiParameter.QUERY,
                description=(
                    "Include rotations that have been closed. Off by default, "
                    "because most screens want the one you are on -- but a "
                    "list you choose from needs the ones you are not."
                ),
            )
        ]
    )
)
class WorkoutCycleViewSet(OwnedViewSetMixin, viewsets.ModelViewSet):
    """Rotations that repeat every N days rather than every week."""

    queryset = WorkoutCycle.objects.prefetch_related("slots__workout").select_related(
        "owner"
    )
    serializer_class = WorkoutCycleSerializer
    permission_classes = [IsAuthenticated]

    def perform_destroy(self, instance):
        # Ending a rotation is not erasing its history. Keep the old rule and
        # days already trained, while withdrawing only future untouched dates
        # generated by this particular rotation. The FK cleanup follows those
        # schedule rows into pending generated planner tasks.
        with transaction.atomic():
            cycle = WorkoutCycle.objects.select_for_update().get(
                pk=instance.pk, owner=self.owner_profile()
            )
            today = today_for(cycle.owner)
            if cycle.effective_until is not None and cycle.effective_until <= today:
                return
            future = WorkoutSchedule.objects.filter(
                owner=cycle.owner,
                source_cycle=cycle,
                scheduled_date__gte=today,
            )
            touched = WorkoutSession.objects.filter(
                repbase_user=cycle.owner,
                workout_id=OuterRef("workout_id"),
            ).annotate(
                training_day=TruncDate(
                    Coalesce("started_at", "ended_at"), tzinfo=zone_for(cycle.owner)
                )
            ).filter(training_day=OuterRef("scheduled_date"))
            delete_schedule_rows(future.annotate(has_session=Exists(touched)).filter(has_session=False))
            end = max(today, cycle.effective_from)
            cycle.effective_until = min(cycle.effective_until, end) if cycle.effective_until else end
            cycle.save(update_fields=["effective_until", "updated_at"])

    def get_queryset(self):
        queryset = self.scope_to_owner(super().get_queryset())
        if self.request.query_params.get("include_ended") not in ("true", "1"):
            queryset = queryset.filter(effective_until__isnull=True)
        return queryset.order_by("-effective_from", "-id")

    def perform_create(self, serializer):
        # A rule can never reach backwards: it starts today, whatever anchor
        # the user picked, so weeks already trained keep resolving through
        # whatever was planned then.
        owner = self.owner_profile()
        today = today_for(owner)
        with transaction.atomic():
            # Making a rotation is choosing it. Two rotations both writing
            # days would put two workouts on the same date with nothing saying
            # which plan either came from.
            self._retire_active_cycles(owner, today)
            cycle = serializer.save(owner=owner, effective_from=today)
            # Written now rather than on a later plan-ahead, so the calendar
            # fills in the moment the rotation is saved.
            self._materialize(cycle, today + timedelta(days=CYCLE_MATERIALIZE_DAYS))

    def _retire_active_cycles(self, owner, handover, keeping=None):
        """Clears the calendar from `handover`, and closes what was running.

        The whole schedule from that date, not only the rows the outgoing
        rotation wrote. A rotation is the plan from the day it starts, so it
        starts on an empty calendar and fills it -- otherwise its days land
        among whatever was already booked and the week reads as two plans at
        once. Everything before the handover is untouched, which is what keeps
        days already trained and the weeks still running on the old rotation.

        Nothing regenerates what this removes: a weekly repeat only writes
        weeks it has not written before, deliberately, so that a day somebody
        cleared stays cleared.
        """
        running = WorkoutCycle.objects.filter(
            owner=owner, effective_until__isnull=True
        )
        if keeping is not None:
            running = running.exclude(pk=keeping.pk)
        running = list(running)

        # Where the clearing starts depends on what was there before, because
        # the two cases want different things.
        #
        # Coming from a hand-made weekly plan, the rotation owns the week it
        # starts: a rotation beginning on Friday over a plan that still fills
        # Monday to Thursday reads as two plans at once, which is the state
        # this rule exists to prevent. So the week is emptied and the rotation
        # fills what is left of it.
        #
        # Coming from another rotation, the one on the way out keeps its days
        # right up to the handover -- that is what makes switching something
        # you can schedule rather than something that happens immediately.
        clear_from = handover if running else week_start_for(handover)

        cleared = clear_schedule_from(owner, clear_from)
        for cycle in running:
            cycle.effective_until = handover
            cycle.save(update_fields=["effective_until", "updated_at"])
        return cleared

    @extend_schema(
        request=CycleActivateSerializer,
        responses=WorkoutCycleSerializer,
        description=(
            "Make this the rotation you are on, from `start_on` -- today if "
            "it is left out. Whatever is running keeps its days right up to "
            "that date and is closed there; this one begins at day 1 on it, "
            "and the calendar is written forward from there."
        ),
    )
    @action(detail=True, methods=["post"])
    def activate(self, request, pk=None):
        owner = self.owner_profile()
        today = today_for(owner)
        # Ended rotations are switchable back to, so this looks past the
        # default filter that hides them.
        cycle = get_object_or_404(
            self.scope_to_owner(WorkoutCycle.objects.all()), pk=pk
        )

        body = CycleActivateSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        start_on = body.validated_data.get("start_on") or today
        if start_on < today:
            raise ValidationError(
                {"start_on": "A rotation cannot start before today."}
            )
        if start_on > plan_ahead_limit(owner):
            raise ValidationError(
                {"start_on": "A rotation can start at most a year from today."}
            )

        with transaction.atomic():
            # The rotation on the way out keeps every day up to the handover,
            # so the weeks between now and the switch stay planned.
            self._retire_active_cycles(owner, start_on, keeping=cycle)
            # Day 1 lands on the start date. Picking a rotation is saying
            # "this is what I am doing from here", and resuming one mid-way
            # through a turn nobody remembers being on is a stranger answer.
            cycle.anchor_date = start_on
            cycle.effective_from = start_on
            cycle.effective_until = None
            cycle.materialized_through = None
            cycle.save(update_fields=[
                "anchor_date", "effective_from", "effective_until",
                "materialized_through", "updated_at",
            ])
            self._materialize(
                cycle, start_on + timedelta(days=CYCLE_MATERIALIZE_DAYS)
            )

        cycle.refresh_from_db()
        return Response(self.get_serializer(cycle).data)

    @extend_schema(
        request=CyclePlanAheadSerializer,
        responses=WorkoutCycleSerializer,
    )
    @action(detail=True, methods=["post"], url_path="plan-ahead")
    def plan_ahead(self, request, pk=None):
        """Writes schedule rows for the rotation up to a date."""
        cycle = get_object_or_404(self.get_queryset(), pk=pk)
        payload = CyclePlanAheadSerializer(data=request.data)
        payload.is_valid(raise_exception=True)

        with transaction.atomic():
            self._materialize(cycle, through=payload.validated_data["through"])

        cycle.refresh_from_db()
        return Response(self.get_serializer(cycle).data)

    @extend_schema(
        request=CycleShiftSerializer,
        responses=CycleShiftResultSerializer,
    )
    @action(detail=True, methods=["post"])
    def shift(self, request, pk=None):
        """Pushes the rest of the rotation back, after an unplanned rest day.

        The anchor moves and every future date moves with it. That is the whole
        reason a rotation is anchored to a date: a weekly rule could only be
        shifted by becoming a rule about a different weekday.
        """
        payload = CycleShiftSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        days = payload.validated_data["days"]
        return self._reanchor(pk, shift_days=days)

    @extend_schema(request=None, responses=CycleShiftResultSerializer)
    @action(detail=True, methods=["post"], url_path="resume-today")
    def resume_today(self, request, pk=None):
        """Makes the next workout in the rotation happen today.

        For somebody who has already drifted: rather than counting how many
        days behind they are, the rotation is re-anchored so the workout they
        owe lands on today and the rest follows from there.
        """
        return self._reanchor(pk, shift_days=None)

    # MARK: - The work

    def _reanchor(self, pk, shift_days):
        cycle = get_object_or_404(self.get_queryset(), pk=pk)
        owner = self.owner_profile()
        today = today_for(owner)

        if shift_days is None:
            # Where the rotation currently says the next workout is. Its
            # position is what has to land on today.
            target_position = None
            for offset in range(0, cycle.length + 1):
                slot = cycle.slot(today + timedelta(days=offset))
                if slot is not None and slot.workout is not None:
                    target_position = slot.position
                    break
            if target_position is None:
                return Response(
                    {"detail": "This rotation has no workouts in it."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            new_anchor = today - timedelta(days=target_position - 1)
            moved = (new_anchor - cycle.anchor_date).days
        else:
            new_anchor = cycle.anchor_date + timedelta(days=shift_days)
            moved = shift_days

        with transaction.atomic():
            # Rows this cycle wrote, from today on, that nothing has happened
            # in yet. Days already trained are history and are left alone; days
            # the user added themselves were never this cycle's to remove.
            future = WorkoutSchedule.objects.filter(
                owner=owner,
                source_cycle=cycle,
                scheduled_date__gte=today,
            )
            touched = WorkoutSession.objects.filter(
                repbase_user=owner,
                workout_id=models.OuterRef("workout_id"),
            ).annotate(
                training_day=TruncDate(Coalesce("started_at", "ended_at"), tzinfo=zone_for(owner))
            ).filter(training_day=models.OuterRef("scheduled_date"))
            removable = future.annotate(
                has_session=Exists(touched)
            ).filter(has_session=False)

            before = future.count()
            removed = delete_schedule_rows(removable)
            kept = before - removed

            # Close the rule in force and open its replacement, rather than
            # editing the anchor in place. The past keeps resolving through
            # what was planned at the time.
            previous_through = cycle.materialized_through
            cycle.effective_until = today
            cycle.save(update_fields=["effective_until", "updated_at"])

            replacement = WorkoutCycle.objects.create(
                owner=owner,
                name=cycle.name,
                length=cycle.length,
                anchor_date=new_anchor,
                effective_from=today,
            )
            WorkoutCycleSlot.objects.bulk_create(
                [
                    WorkoutCycleSlot(
                        cycle=replacement,
                        position=slot.position,
                        workout=slot.workout,
                    )
                    for slot in cycle.slots.all()
                ]
            )

            scheduled = self._materialize(
                replacement,
                through=previous_through or today,
            )

        replacement.refresh_from_db()
        return Response(
            CycleShiftResultSerializer(
                {
                    "cycle": replacement,
                    "days_shifted": moved,
                    "removed": removed,
                    "scheduled": scheduled,
                    "kept": kept,
                }
            ).data
        )

    def _materialize(self, cycle, through):
        """Writes one schedule row per workout slot up to `through`.

        Returns how many were written. Days already holding this workout are
        left as they are: scheduling the same workout twice on one day would
        read as two sessions to everything that counts them.
        """
        # All callers hold a transaction. Re-read under the cycle lock so a
        # stale plan-ahead request cannot write days after the rotation ended.
        cycle.refresh_from_db(from_queryset=WorkoutCycle.objects.select_for_update())
        owner = cycle.owner
        # A day per row, up to a date the client chose. See PLAN_AHEAD_LIMIT_DAYS.
        through = min(through, plan_ahead_limit(owner))
        start = max(cycle.effective_from, today_for(cycle.owner))
        if cycle.materialized_through and cycle.materialized_through >= start:
            start = cycle.materialized_through + timedelta(days=1)

        written = 0
        day = start
        while day <= through:
            if cycle.effective_until and day >= cycle.effective_until:
                break
            slot = cycle.slot(day)
            if slot is not None and slot.workout_id is not None:
                _, created = WorkoutSchedule.objects.get_or_create(
                    owner=owner,
                    workout_id=slot.workout_id,
                    scheduled_date=day,
                    defaults={"source_cycle": cycle},
                )
                if created:
                    written += 1
            day += timedelta(days=1)

        if through >= (cycle.materialized_through or cycle.effective_from):
            cycle.materialized_through = through
            cycle.save(update_fields=["materialized_through", "updated_at"])
        return written
