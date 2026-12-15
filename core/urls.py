from django.urls import path
from .direct_messages import InboxView, ThreadView, MarkReadView, MessageReportView
from .consent_views import SafetyConsentView, AccountAgreementView
from .cookbook_views import CookbookViewSet
from .calendar_sharing_views import (CalendarInvitationViewSet, CalendarShareRecipientViewSet,
                                     CalendarShareViewSet, SharedCalendarViewSet)
from .video_pipeline_views import UploadStart, UploadFinish, PlaybackEvent, serve_asset
from rest_framework.routers import DefaultRouter
from .access_views import (MyAccessView, AccessUsersView, UserAccessView, UserStatusView,
                           ModerationReportsView, ModerationDecisionView)
from .push_views import PushDeviceRegistrationView
from .community_views import CommunitySpotlightView
from .web_auth import BrowserSessionView, BrowserLoginView, BrowserRegisterView, BrowserLogoutView
from .health_views import AppleHealthConnectionView, HealthWorkoutListView

from .for_you import (
    ForYouHistoryView,
    ForYouPreferencesView,
    ForYouView,
    ImpressionsView,
    SocialFeaturesView,
    SuggestedPeopleView,
    SuggestionDismissalView,
)
from .views import (
    BlockViewSet,
    FollowRequestViewSet,
    NotificationViewSet,
    BodyWeightEntryViewSet,
    DailyStepCountViewSet,
    FeedViewSet,
    ExerciseProgressView,
    ExerciseViewSet,
    GearViewSet,
    WorkoutCycleViewSet,
    HealthWorkoutImportView,
    TrainingStatsView,
    PostCommentViewSet,
    PostViewSet,
    PreviousSetsView,
    FoodEntryViewSet,
    FoodMealViewSet,
    GymViewSet,
    NutritionGoalView,
    SavedFoodMealViewSet,
    LoginView,
    LogoutView,
    ClearScheduleView,
    MeHighlightsView,
    MeSocialLinksView,
    MePhotoView,
    MePromptsView,
    MeView,
    RegisterView,
    RepbaseUserViewSet,
    FoodSearchView,
    FoodDiscoverView,
    PersonalizationView,
    PasswordResetConfirmView,
    PasswordResetRequestView,
    RotateTokenView,
    SessionExerciseViewSet,
    SetEntryViewSet,
    PlannerEntryViewSet,
    WorkoutExerciseViewSet,
    WorkoutRecurrenceViewSet,
    WorkoutScheduleViewSet,
    WorkoutSessionViewSet,
    WorkoutTemplateViewSet,
)


router = DefaultRouter()
router.register("users", RepbaseUserViewSet)
router.register("exercises", ExerciseViewSet, basename="exercise")
router.register("workouts", WorkoutTemplateViewSet)
router.register("workout-exercises", WorkoutExerciseViewSet)
router.register("schedules", WorkoutScheduleViewSet)
router.register("recurrences", WorkoutRecurrenceViewSet)
router.register("planner", PlannerEntryViewSet)
router.register("calendar/shares", CalendarShareViewSet, basename="calendar-share")
router.register("calendar/invitations", CalendarInvitationViewSet, basename="calendar-invitation")
router.register("calendar/share-recipients", CalendarShareRecipientViewSet, basename="calendar-share-recipient")
router.register("calendar/shared", SharedCalendarViewSet, basename="shared-calendar")
router.register("gyms", GymViewSet)
router.register("food/meals", FoodMealViewSet)
router.register("food/entries", FoodEntryViewSet)
router.register("food/saved-meals", SavedFoodMealViewSet)
router.register("food/cookbooks", CookbookViewSet)
router.register("social/posts", PostViewSet)
router.register("social/comments", PostCommentViewSet)
# An explicit basename: this viewset is a second view over Post, and the
# router would otherwise derive "post" for both and register two url names
# that shadow each other.
router.register("social/feed", FeedViewSet, basename="feed")
router.register(
    "social/follow-requests", FollowRequestViewSet, basename="follow-request"
)
router.register(
    "social/notifications", NotificationViewSet, basename="notification"
)
router.register("social/blocks", BlockViewSet)
router.register("sessions", WorkoutSessionViewSet)
router.register("session-exercises", SessionExerciseViewSet)
router.register("set-entries", SetEntryViewSet)
router.register("gear", GearViewSet, basename="gear")
router.register("cycles", WorkoutCycleViewSet, basename="cycle")
router.register("body-weight", BodyWeightEntryViewSet)
router.register("step-counts", DailyStepCountViewSet, basename="step-count")

from .sound_views import PromptsView, RestoreSoundView, SoundPostsView, SoundsView, SoundView  # noqa: E402

urlpatterns = [
    path("social/inbox/", InboxView.as_view(), name="direct-inbox"),
    path("social/inbox/<int:peer_id>/", ThreadView.as_view(), name="direct-thread"),
    path("social/inbox/<int:peer_id>/read/", MarkReadView.as_view(), name="direct-read"),
    path("social/inbox/messages/<int:message_id>/report/", MessageReportView.as_view(), name="direct-report"),
    path("integrations/apple-health/", AppleHealthConnectionView.as_view(), name="apple-health-connection"),
    path("integrations/workouts/", HealthWorkoutListView.as_view(), name="health-workouts"),
    path('me/agreements/', AccountAgreementView.as_view(), name='account-agreements'),
    path('me/safety-consent/', SafetyConsentView.as_view(), name='safety-consent'),
    path('social/posts/<int:post_id>/video-upload/', UploadStart.as_view(), name='video-upload-start'),
    path('video-uploads/<uuid:job_id>/complete/', UploadFinish.as_view(), name='video-upload-complete'),
    path('video-events/', PlaybackEvent.as_view(), name='video-event'),
    path('video-assets/', serve_asset, name='video-asset'),
    path('web/session/', BrowserSessionView.as_view(), name='web-session'),
    path('web/login/', BrowserLoginView.as_view(), name='web-login'),
    path('web/register/', BrowserRegisterView.as_view(), name='web-register'),
    path('web/logout/', BrowserLogoutView.as_view(), name='web-logout'),
    path('social/sounds/', SoundsView.as_view(), name='sounds'),
    path('social/sounds/<int:pk>/', SoundView.as_view(), name='sound'),
    path('social/sounds/<int:pk>/restore/', RestoreSoundView.as_view(), name='sound-restore'),
    path('social/sounds/<int:pk>/posts/', SoundPostsView.as_view(), name='sound-posts'),
    path('social/prompts/', PromptsView.as_view(), name='post-prompts'),
    path('social/spotlight/', CommunitySpotlightView.as_view(), name='community-spotlight'),
    path('me/access/', MyAccessView.as_view(), name='my-access'),
    path('administration/users/', AccessUsersView.as_view(), name='access-users'),
    path('administration/users/<int:profile_id>/access/', UserAccessView.as_view(), name='user-access'),
    path('administration/users/<int:profile_id>/status/', UserStatusView.as_view(), name='user-status'),
    path('administration/reports/', ModerationReportsView.as_view(), name='moderation-reports'),
    path('administration/reports/<str:kind>/<int:report_id>/decision/', ModerationDecisionView.as_view(), name='moderation-decision'),
    path("push/devices/", PushDeviceRegistrationView.as_view(), name="push-device-registration"),
    path(
        "sessions/previous-sets/",
        PreviousSetsView.as_view(),
        name="previous-sets",
    ),
    path("social/for-you/", ForYouView.as_view(), name="for-you"),
    path("social/impressions/", ImpressionsView.as_view(), name="impressions"),
    path("social/features/", SocialFeaturesView.as_view(), name="social-features"),
    path(
        "social/for-you/preferences/",
        ForYouPreferencesView.as_view(),
        name="for-you-preferences",
    ),
    path("social/for-you/history/", ForYouHistoryView.as_view(), name="for-you-history"),
    path(
        "social/suggested-people/",
        SuggestedPeopleView.as_view(),
        name="suggested-people",
    ),
    path(
        "social/suggested-people/<int:pk>/dismiss/",
        SuggestionDismissalView.as_view(),
        name="suggestion-dismissal",
    ),
    path("auth/register/", RegisterView.as_view(), name="register"),
    path("auth/login/", LoginView.as_view(), name="login"),
    path("food/search/", FoodSearchView.as_view(), name="food-search"),
    path("food/discover/", FoodDiscoverView.as_view(), name="food-discover"),
    path(
        "me/personalization/",
        PersonalizationView.as_view(),
        name="personalization",
    ),
    path(
        "auth/password-reset/",
        PasswordResetRequestView.as_view(),
        name="password-reset",
    ),
    path(
        "auth/password-reset/confirm/",
        PasswordResetConfirmView.as_view(),
        name="password-reset-confirm",
    ),
    path("auth/rotate-token/", RotateTokenView.as_view(), name="rotate-token"),
    path("auth/logout/", LogoutView.as_view(), name="logout"),
    path("me/", MeView.as_view(), name="me"),
    path("me/photo/", MePhotoView.as_view(), name="me-photo"),
    path("me/prompts/", MePromptsView.as_view(), name="me-prompts"),
    path("me/highlights/", MeHighlightsView.as_view(), name="me-highlights"),
    path(
        "schedules/clear/",
        ClearScheduleView.as_view(),
        name="clear-schedule",
    ),
    path(
        "me/social-links/",
        MeSocialLinksView.as_view(),
        name="me-social-links",
    ),
    path("food/goals/", NutritionGoalView.as_view(), name="nutrition-goals"),
    path(
        "sessions/training-stats/",
        TrainingStatsView.as_view(),
        name="training-stats",
    ),
    path(
        "sessions/import-health/",
        HealthWorkoutImportView.as_view(),
        name="import-health",
    ),
    path(
        "progress/exercises/<int:exercise_id>/",
        ExerciseProgressView.as_view(),
        name="exercise-progress",
    ),
] + router.urls
