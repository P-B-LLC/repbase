import copy
import math
import pathlib
import re
import uuid
from datetime import timedelta
from decimal import Decimal
from urllib.parse import urlparse, urlunparse

import functools
from functools import cached_property

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction
from django.db.models.functions import Coalesce
from .video_jobs_models import VideoJob, VideoStoredObject, VideoMetric, VideoDailyUpload  # noqa: F401
from .analytics_models import (  # noqa: F401
    AnalyticsAccess, DailyActiveAccount, DailyApiMetric, SocialDailyCounter, SocialInsightSnapshot,
)
from .health_models import AppleHealthConnection, HealthWorkoutRecord  # noqa: F401
from .access_models import AccountAccess, AccessPolicyLock, AccessAudit, CommunitySpotlight  # noqa: F401
from .schedule_sync import remove_unfinished_generated_tasks
from .activities import (
    DEFAULT_ACTIVITY,
    LEGACY_DEFAULT_ACTIVITY,
    TIMED_ACTIVITIES,
    TIMED_FAMILIES,
    ACTIVITIES,
)
from .exercise_library import muscle_index_for, search_text_for
from zoneinfo import ZoneInfo, available_timezones

from django.utils import timezone


class AccountAgreementAcceptance(models.Model):
    """Explicit acceptance of a particular signup agreement; never backfilled."""
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    version = models.CharField(max_length=100)
    accepted_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['user', 'version'], name='unique_account_agreement')]


class ModerationConsent(models.Model):
    """Account-scoped permission; never inferred from legacy submission headers."""
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    version = models.CharField(max_length=100)
    granted = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)


class TrackValue:
    """A number derived from a session's GPS track.

    Read from the stored summary when there is one, computed from the points
    when there is not, and remembered on the instance either way.

    The point of it is the session list. Four of these are read from list
    responses -- the app plots distance, pace and climb per session to show
    progress on a named workout -- so every one of them used to walk every
    point of every session in the page, fifty at a time. A one-hour run at one
    fix a second is 3,600 rows; the numbers they produce are seven floats and
    a short list that cannot change once the track is uploaded.

    So they are computed once, when the points arrive, and stored. Nothing
    else in the codebase writes SessionRoutePoint, which is what makes a
    stored summary safe rather than a second version of the truth waiting to
    disagree with the first.

    Computing remains the fallback rather than being deleted. A session whose
    summary was never written still answers correctly, just slowly, which is
    the right way round: no route has ever been recorded against this
    database, so the fallback is for rows that should not exist rather than a
    path anything depends on.
    """

    def __init__(self, compute):
        self.compute = compute
        functools.update_wrapper(self, compute)

    def __set_name__(self, owner, name):
        self.name = name

    def __get__(self, instance, owner=None):
        if instance is None:
            return self
        summary = instance.route_summary
        if summary is not None and self.name in summary:
            value = summary[self.name]
        else:
            value = self.compute(instance)
        # Shadow the descriptor on the instance, exactly as cached_property
        # does, so repeated reads during one serialization cost nothing.
        instance.__dict__[self.name] = value
        return value


class SaveReceipt(models.Model):
    """A successful create and its replay response, committed together."""

    # Full payload retention, NOT key retention. Phones retain uncertain saves
    # indefinitely. A compact 409 tombstone reserves the key until account
    # deletion and prevents a later retry from creating the same object twice.
    RETENTION = timedelta(days=30)

    owner = models.ForeignKey("RepbaseUser", on_delete=models.CASCADE)
    key = models.UUIDField()
    path = models.CharField(max_length=255)
    request_hash = models.CharField(max_length=64)
    response = models.JSONField()
    status_code = models.PositiveSmallIntegerField(default=201)
    # Indexed for payload compaction. Used keys intentionally remain for the
    # account lifetime; only full replay bodies have a retention window.
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["owner", "path", "key"], name="unique_save_receipt")]

    @classmethod
    def prune(cls, now=None):
        """Compact expired payloads, never delete used keys. Returns count."""
        cutoff = (now or timezone.now()) - cls.RETENTION
        return cls.objects.filter(created_at__lt=cutoff, status_code__lt=300).update(
            status_code=409,
            response={'detail': 'This save was already processed, but its replay response has expired. Check your saved history before creating a new entry.'},
        )


positive_decimal = MinValueValidator(Decimal("0.01"))

EARTH_RADIUS_KM = 6371.0088

#: Below this the user is treated as stopped rather than moving, so waiting at
#: a crossing does not count against their pace.
MOVING_SPEED_FLOOR_KMH = 2.0

#: The same floor expressed for the device's own speed readings, which arrive
#: in meters per second.
MOVING_SPEED_FLOOR_MPS = 0.5

#: A gap longer than this means tracking lapsed rather than the user standing
#: still, so it is left out of moving time entirely.
MAX_ROUTE_GAP_SECONDS = 60.0

#: A mile in kilometres, exactly. Distances are stored in kilometres; this is
#: what turns them into the unit the app reads in.
MILE_KM = 1.609344


class CardioMachine(models.TextChoices):
    """Machines a workout can finish on.

    A finisher belongs to the workout it follows rather than being a workout of
    its own, so it is recorded on the template and on the session instead of
    creating a second schedule.
    """

    TREADMILL = "treadmill", "Treadmill"
    STATIONARY_BIKE = "stationary_bike", "Stationary Bike"
    STAIR_MASTER = "stair_master", "Stair Master"
    ELLIPTICAL = "elliptical", "Elliptical"
    ROWING_MACHINE = "rowing_machine", "Rowing Machine"
    ASSAULT_BIKE = "assault_bike", "Assault Bike"
    SKI_ERG = "ski_erg", "Ski Erg"
    OTHER = "other", "Other"


#: Reps beyond this stop predicting a one-rep max usefully, so a long set is
#: not treated as a record attempt.
ONE_REP_MAX_REP_LIMIT = 12


def estimated_one_rep_max(weight_kg, reps):
    """Epley estimate of the most that could be lifted once.

    Lets a heavier set of five count as progress over a lighter single, which
    a raw heaviest-weight comparison alone would miss.
    """
    if not weight_kg or not reps or reps < 1:
        return None
    if reps > ONE_REP_MAX_REP_LIMIT:
        return None
    return float(weight_kg) * (1 + reps / 30.0)


#: GPS measures height far less precisely than position, wandering by several
#: meters even standing still, so only sustained changes count as climbing.
#: Set too low, a flat run reports a hill that was never there.
ELEVATION_NOISE_METERS = 3.0

#: Readings are averaged over this many samples before any climb is measured,
#: which removes the sample-to-sample wobble the threshold alone cannot.
ELEVATION_SMOOTHING_WINDOW = 5


def _accumulate(altitudes, ascending):
    """Total climb or descent in a smoothed altitude series.

    Both filters are needed and neither suffices alone. Smoothing removes the
    sample-to-sample wobble, but summing every remaining rise still adds up the
    residue over hundreds of fixes and invents a hill. Waiting until the height
    has moved clear of a reference point discards that residue, and because the
    reference only moves when the threshold is crossed, a long steady climb is
    still counted in full.
    """
    total = 0.0
    reference = altitudes[0]
    for altitude in altitudes[1:]:
        change = altitude - reference if ascending else reference - altitude
        if change >= ELEVATION_NOISE_METERS:
            total += change
            reference = altitude
        elif change <= -ELEVATION_NOISE_METERS:
            # Moving the other way resets the baseline, so the next climb is
            # measured from the valley rather than the previous summit.
            reference = altitude
    return total


def smoothed(values, window=ELEVATION_SMOOTHING_WINDOW):
    """Moving average over a series, used to settle noisy altitude readings."""
    if window <= 1 or len(values) < window:
        return list(values)
    result = []
    for index in range(len(values)):
        start = max(0, index - window // 2)
        end = min(len(values), start + window)
        chunk = values[start:end]
        result.append(sum(chunk) / len(chunk))
    return result


def haversine_km(lat1, lon1, lat2, lon2):
    """Great-circle distance between two coordinates, in kilometers."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lambda = math.radians(lon2 - lon1)
    a = (
        math.sin(delta_phi / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2) ** 2
    )
    return 2 * EARTH_RADIUS_KM * math.asin(math.sqrt(a))


def profile_photo_path(instance, filename):
    """Where an uploaded profile photo lives.

    Named from the profile id and a random suffix rather than the uploaded
    filename, which is chosen by the client and would otherwise let one user
    overwrite another's file or leak whatever they happened to call it.
    """
    suffix = pathlib.Path(filename).suffix.lower() or ".jpg"
    return f"profile-photos/{instance.pk or 'new'}-{uuid.uuid4().hex}{suffix}"


class RepbaseUser(models.Model):
    class UnitPreference(models.TextChoices):
        METRIC = "metric", "Metric (kg/cm)"
        IMPERIAL = "imperial", "Imperial (lb/in)"

    class TrainingStyle(models.TextChoices):
        """What kind of athlete someone is.

        A fixed list rather than free text: it is shown on a public profile and
        used to find people who train the way you do, neither of which works
        when everyone spells it differently.
        """

        POWERLIFTING = "powerlifting", "Powerlifting"
        BODYBUILDING = "bodybuilding", "Bodybuilding"
        CROSSFIT = "crossfit", "CrossFit"
        WEIGHTLIFTING = "weightlifting", "Olympic weightlifting"
        ROCK_CLIMBING = "rock_climbing", "Rock climbing"
        TRIATHLON = "triathlon", "Triathlon"
        RUNNING = "running", "Running"
        CYCLING = "cycling", "Cycling"
        SWIMMING = "swimming", "Swimming"
        CALISTHENICS = "calisthenics", "Calisthenics"
        GENERAL_FITNESS = "general_fitness", "General fitness"
        OTHER = "other", "Other"

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="repbase_profile",
    )
    birthdate = models.DateField(null=True, blank=True)
    height_cm = models.PositiveIntegerField(null=True, blank=True)
    weight_kg = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[positive_decimal],
    )
    target_weight_kg = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[positive_decimal],
    )
    #: Steps a day the user is aiming for.
    #:
    #: On the profile rather than in the app's own storage, so it follows the
    #: account the way target weight does. Eight thousand to start, which is
    #: the figure the widget showed when nobody could change it.
    daily_step_goal = models.PositiveIntegerField(default=8000)
    unit_preference = models.CharField(
        max_length=10,
        choices=UnitPreference.choices,
        default=UnitPreference.METRIC,
    )
    #: The uploaded file. Replaces a URL field that nothing could ever set,
    #: since the app had no way to host an image.
    profile_photo = models.ImageField(
        upload_to=profile_photo_path,
        blank=True,
        null=True,
    )
    #: Free text the user writes about themselves. Bounded so a profile stays
    #: something you can read at a glance.
    bio = models.CharField(max_length=300, blank=True)
    #: Set when the user joins one. Null means they have not said where they
    #: train, which is different from having no gym.
    gym = models.ForeignKey(
        "Gym",
        on_delete=models.SET_NULL,
        related_name="members",
        null=True,
        blank=True,
    )
    #: Each measurement is its own decision. A single flag forced height,
    #: weight and goal weight to be shared or withheld together.
    #: The IANA zone this person lives in, e.g. "America/Chicago".
    #:
    #: Stored per user rather than changing TIME_ZONE, which would only move
    #: the problem to whoever lives somewhere else. Everything is still stored
    #: in UTC; this decides only what "today" means when a date is derived
    #: from a moment.
    time_zone = models.CharField(max_length=64, default="UTC")
    shows_height = models.BooleanField(default=False)
    shows_weight = models.BooleanField(default=False)
    shows_target_weight = models.BooleanField(default=False)
    #: Whether anybody but the owner may read this profile.
    #:
    #: Public by default, because that is what every account created before
    #: this field existed already was, and a migration that quietly hid them
    #: all would be a surprise in the wrong direction.
    #:
    #: Separate from the three shows_* switches rather than a fourth one: those
    #: choose which measurements a public profile states, and this decides
    #: whether there is a public profile for them to appear on at all.
    is_profile_public = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    @property
    def first_name(self):
        return self.user.first_name

    @property
    def last_name(self):
        return self.user.last_name

    @property
    def username(self):
        return self.user.username

    @property
    def email(self):
        return self.user.email

    def __str__(self):
        return self.user.get_full_name() or self.user.username


class Exercise(models.Model):
    name = models.CharField(max_length=150)
    #: A heading the app prints ("Chest", "Legs"). Free text on a custom
    #: exercise; on a library one, the region of its first primary muscle.
    muscle_group = models.CharField(max_length=100, blank=True)
    created_by = models.ForeignKey(
        RepbaseUser,
        on_delete=models.CASCADE,
        related_name="custom_exercises",
        null=True,
        blank=True,
    )

    # Everything below comes from the shared exercise library
    # (`core/exercise_library.py`) and is written only by its sync. A custom
    # exercise -- one a person made -- leaves all of it empty, and the API
    # never writes it: these describe the library's exercise, and a person's
    # own is described by its name.

    #: The library's identifier, stable across renames. What the sync finds a
    #: row by. Null rather than blank on everything outside the library,
    #: because a unique column can hold any number of nulls but only one "".
    slug = models.CharField(max_length=100, null=True, blank=True, unique=True)
    #: Other names people know it by ("Bench" for "Barbell Bench Press").
    aliases = models.JSONField(default=list, blank=True)
    category = models.CharField(max_length=50, blank=True)
    equipment = models.CharField(max_length=50, blank=True)
    movement_pattern = models.CharField(max_length=50, blank=True)
    level = models.CharField(max_length=50, blank=True)
    mechanic = models.CharField(max_length=50, blank=True)
    force = models.CharField(max_length=50, blank=True)
    #: The base movement a variation belongs to, so "Incline Dumbbell Press"
    #: and "Bench Press" can be offered as alternatives to each other.
    family = models.CharField(max_length=100, blank=True)
    primary_muscles = models.JSONField(default=list, blank=True)
    secondary_muscles = models.JSONField(default=list, blank=True)
    disciplines = models.JSONField(default=list, blank=True)
    #: Steps, in order.
    instructions = models.JSONField(default=list, blank=True)
    #: The lower-cased name and aliases, one per line, for `?search=`.
    #:
    #: A column rather than a search over `aliases` because a JSON list
    #: cannot be matched by substring on SQLite and PostgreSQL alike. Kept
    #: current by `save()` and by the library sync (which a migration runs
    #: with a historical model that has no `save()` of this class's).
    search_text = models.TextField(blank=True, editable=False)
    #: `primary_muscles` as `|lats|biceps|`, for the `?muscle=` filter. See
    #: `exercise_library.muscle_index_for` for why it is not a JSON lookup.
    primary_muscle_index = models.TextField(blank=True, editable=False)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("name",)

    def save(self, *args, **kwargs):
        self.search_text = search_text_for(self.name, self.aliases)
        self.primary_muscle_index = muscle_index_for(self.primary_muscles)
        update_fields = kwargs.get("update_fields")
        if update_fields is not None:
            kwargs["update_fields"] = {*update_fields, "search_text", "primary_muscle_index"}
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name


class WorkoutTemplate(models.Model):
    class WorkoutType(models.TextChoices):
        LIFTING = "lifting", "Lifting"
        RUNNING = "running", "Running"
        BIKING = "biking", "Biking"
        SWIMMING = "swimming", "Swimming"

    #: Types logged as a distance covered rather than as weighted reps.
    DISTANCE_TYPES = (
        WorkoutType.RUNNING,
        WorkoutType.BIKING,
        WorkoutType.SWIMMING,
    )

    owner = models.ForeignKey(
        RepbaseUser,
        on_delete=models.CASCADE,
        related_name="workout_templates",
    )
    name = models.CharField(max_length=150)
    #: The legacy tracking family: what an app build from before activities
    #: draws this workout as. Kept in step with `activity` by the serializer,
    #: and never given a fifth value -- see `core.activities`.
    workout_type = models.CharField(
        max_length=20,
        choices=WorkoutType.choices,
        default=WorkoutType.LIFTING,
    )
    #: What the workout is: a slug from `core.activities.ACTIVITIES`.
    #:
    #: No `choices`, deliberately. Choices would make it an enum in the
    #: contract, and a response enum cannot grow without breaking the
    #: generated Swift client. It is checked against the registry by the
    #: serializers instead.
    #:
    #: Blank only until it is saved: `save()` fills it from `workout_type`, so
    #: every path that makes a workout -- the API, a Health import, saving
    #: somebody's post -- ends up with one, and every row from before this
    #: column was backfilled the same way by migration 0084.
    activity = models.CharField(max_length=40, blank=True, default="")
    # Private identity for the importer's templates; names are not identities.
    health_import_activity = models.CharField(max_length=40, null=True, blank=True, editable=False)
    #: Optional cardio to finish on. Blank means the workout ends with its
    #: exercises. This is part of the workout, not a second one scheduled
    #: after it.
    # Nullable rather than blank: "no finisher" is an absent value, and a
    # null field generates a plain optional in clients instead of a
    # choice-or-empty-string union.
    cardio_machine = models.CharField(
        max_length=20,
        choices=CardioMachine.choices,
        null=True,
        blank=True,
        default=None,
    )
    #: How long the finisher is meant to last, if the user set a target.
    cardio_target_minutes = models.PositiveIntegerField(null=True, blank=True)
    description = models.TextField(blank=True)
    #: The post this was copied from, when it was not made from scratch.
    #:
    #: Saving is idempotent on this: tapping Save on the same post twice
    #: hands back the copy already made rather than a second one. Without it
    #: the only thing to match on was the name, which the copy has already
    #: had a number appended to -- so every tap looked like a new meal and
    #: three taps filled the folder with "Meal 1", "Meal 1 2", "Meal 1 3".
    #:
    #: SET_NULL rather than CASCADE. The copy is the reader's own once made;
    #: the author deleting their post is not the reader losing their meal. It
    #: only stops being deduplicated, which cannot matter -- the post it
    #: would have been deduplicated against is gone.
    source_post = models.ForeignKey(
        "Post",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="%(class)s_copies",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("name",)
        constraints = [
            models.UniqueConstraint(
                fields=("owner", "name"),
                name="unique_workout_name_per_owner",
            ),
            models.UniqueConstraint(fields=("owner", "health_import_activity"),
                                    name="unique_health_template_activity")
        ]

    def save(self, *args, **kwargs):
        if not self.activity:
            self.activity = LEGACY_DEFAULT_ACTIVITY.get(self.workout_type, DEFAULT_ACTIVITY)
            update_fields = kwargs.get("update_fields")
            if update_fields is not None:
                kwargs["update_fields"] = {*update_fields, "activity"}
        super().save(*args, **kwargs)

    @property
    def activity_or_default(self):
        """The activity, even for a row written around `save()`."""
        return self.activity or LEGACY_DEFAULT_ACTIVITY.get(self.workout_type, DEFAULT_ACTIVITY)

    def __str__(self):
        return self.name


#: The same choice set as `WorkoutTemplate.WorkoutType`, reachable by import.
#:
#: Only the schema needs this. `ENUM_NAME_OVERRIDES` resolves its values with
#: `import_string`, which splits on the last dot and imports everything before
#: it as a module -- so a class nested inside a model cannot be named there at
#: all. Aliasing it here settles the generated Swift type's name without
#: copying the choices into settings, where they would quietly drift the first
#: time somebody adds a workout type.
WorkoutTypeChoices = WorkoutTemplate.WorkoutType


class SetType(models.TextChoices):
    """What kind of set a set is: the plan's word for it and the log's.

    Module level rather than nested in SetEntry, for the reason
    `WorkoutTypeChoices` exists: the same four values describe a logged set
    (`SetEntry.set_type`) and each planned set of a workout
    (`WorkoutExercise.set_types`), and `ENUM_NAME_OVERRIDES` has to be able to
    import them to give both one schema name, SetTypeEnum.

    The distinction that matters to the server is warm-up against the rest.
    A warm-up is a real set -- it was performed, it is logged and it counts
    towards `logged_set_count` -- but it is deliberately light, so it is not a
    performance: it never sets a record, never draws a point on a progress
    chart and never becomes a profile's best lift. Drop sets and sets to
    failure are working sets and count like normal ones.

    Adding a fifth value is a breaking change for the generated Swift client,
    which decodes a response enum strictly (see TESTING.md, "Contract
    changes"). Ship any new value to the clients before the server sends it.
    """

    NORMAL = "normal", "Normal"
    WARMUP = "warmup", "Warm-up"
    DROP = "drop", "Drop set"
    FAILURE = "failure", "Failure"


#: The longest rest a plan may ask for between sets, in seconds. An hour is
#: already far past any real rest; the bound is there so the number is one a
#: timer can show rather than a typo that sets one for a week.
MAX_REST_SECONDS = 3600

#: The highest superset number. Supersets are labelled within one workout,
#: and a workout has a few at most, so this only refuses nonsense.
MAX_SUPERSET_GROUP = 100

#: The most planned sets that may each be given a type. Far beyond any real
#: exercise; it bounds how much one plan item can make the server store.
MAX_PLANNED_SET_TYPES = 50


class WorkoutExercise(models.Model):
    workout = models.ForeignKey(
        WorkoutTemplate,
        on_delete=models.CASCADE,
        related_name="workout_exercises",
    )
    exercise = models.ForeignKey(
        Exercise,
        on_delete=models.PROTECT,
        related_name="workout_entries",
    )
    order = models.PositiveIntegerField(default=1)
    target_sets = models.PositiveIntegerField(default=1)
    target_reps = models.PositiveIntegerField(null=True, blank=True)
    target_weight_kg = models.DecimalField(
        max_digits=7,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[positive_decimal],
    )
    notes = models.CharField(max_length=300, blank=True)
    #: How long to rest after each set of this exercise, in seconds.
    #:
    #: Null and zero mean different things, and both are needed. Null is "the
    #: plan does not say", so the app falls back to the person's own default
    #: rest; zero is "no rest timer at all", which is what somebody moving
    #: straight on to the next exercise of a superset wants. Collapsing the two
    #: would make one of them impossible to plan.
    rest_seconds = models.PositiveIntegerField(
        null=True,
        blank=True,
        validators=[MaxValueValidator(MAX_REST_SECONDS)],
    )
    #: Which superset this exercise belongs to, if any.
    #:
    #: A label rather than a link: relations in the same workout carrying the
    #: same number are performed back to back as one superset, in their
    #: `order`. Null is the ordinary case -- an exercise done on its own. A
    #: number shared with nothing else in the workout is not an error, just a
    #: superset of one, which is what a superset becomes halfway through being
    #: built in the editor.
    superset_group = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        validators=[
            MinValueValidator(1),
            MaxValueValidator(MAX_SUPERSET_GROUP),
        ],
    )
    #: The kind of each planned set, in order: `set_types[0]` is set one.
    #:
    #: A list on the relation rather than a row per planned set, because a
    #: plan's sets have nothing else of their own -- the targets are per
    #: exercise -- and a table of one-column rows would cost a join on every
    #: workout read for what is, nearly always, an empty list.
    #:
    #: Empty means every set is normal, which is how every relation written
    #: before this field read. Shorter than `target_sets` means the sets past
    #: its end are normal. Never longer: a type for a set the plan does not
    #: have describes nothing, so the serializers refuse one that is sent and
    #: trim one that a lower `target_sets` leaves behind.
    #:
    #: Values are `SetType`s. JSONField cannot hold `choices`, so they are
    #: checked by the serializers that write it.
    set_types = models.JSONField(default=list, blank=True)
    #: Ordered explicit per-set targets. Empty preserves the legacy aggregate
    #: targets. No logged data lives here; set IDs survive edits and reorders.
    planned_sets = models.JSONField(default=list, blank=True)

    def snapshot_planned_sets(self):
        if self.planned_sets:
            return copy.deepcopy(self.planned_sets)
        # Freeze what the old plan meant when the session was created. Do not
        # backfill historical sessions from a plan that may since have changed.
        if self.target_sets > MAX_PLANNED_SET_TYPES:
            raise ValidationError("This plan has too many sets. Reduce it before starting.")
        result = []
        for index in range(self.target_sets):
            kind = self.set_types[index] if index < len(self.set_types) else SetType.NORMAL
            warmup = kind == SetType.WARMUP
            result.append({
                "id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"rytivo:workout-exercise:{self.pk}:set:{index + 1}")),
                "set_type": kind,
                "target_reps": self.target_reps if not warmup and self.target_reps else None,
                "target_weight_kg": format(self.target_weight_kg, ".2f") if not warmup and self.target_weight_kg is not None else None,
            })
        return result

    class Meta:
        ordering = ("order", "id")
        constraints = [
            models.UniqueConstraint(
                fields=("workout", "order"),
                name="unique_exercise_order_per_workout",
            )
        ]

    def __str__(self):
        return f"{self.workout}: {self.exercise}"


class WorkoutSchedule(models.Model):
    owner = models.ForeignKey(
        RepbaseUser,
        on_delete=models.CASCADE,
        related_name="workout_schedules",
    )
    workout = models.ForeignKey(
        WorkoutTemplate,
        on_delete=models.CASCADE,
        related_name="schedule_entries",
    )
    #: The cycle that generated this day, when one did. Null for a day
    #: the user scheduled themselves or a weekly repeat produced.
    #: Shifting a rotation rewrites its own future rows and must leave
    #: every other row alone, which it cannot do without knowing which
    #: rows are its own — the same lesson as planner_synced_at.
    source_cycle = models.ForeignKey(
        "WorkoutCycle",
        on_delete=models.SET_NULL,
        related_name="generated_schedules",
        null=True,
        blank=True,
    )
    scheduled_date = models.DateField(db_index=True)
    #: The weekly repeat that planned this day, if it was not chosen by hand.
    #: Kept so ending a repeat clears the days it added and nothing else.
    source_recurrence = models.ForeignKey(
        "WorkoutRecurrence",
        on_delete=models.SET_NULL,
        related_name="planned_schedules",
        null=True,
        blank=True,
    )
    notes = models.CharField(max_length=300, blank=True)
    #: When this day was first given its planner task, if it ever was.
    #:
    #: Deleting the task removes this day as well (see `core.schedule_sync`),
    #: so a day ahead that has been offered a task and lost it is repaired by
    #: the next sync. A day already past is left as it is: this is what tells
    #: "never offered" from "the task went before deleting it unplanned the
    #: day", which only the past can still hold.
    planner_synced_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("scheduled_date", "id")
        constraints = [
            models.UniqueConstraint(
                fields=("owner", "workout", "scheduled_date"),
                name="unique_scheduled_workout_per_day",
            )
        ]

    def __str__(self):
        return f"{self.scheduled_date}: {self.workout}"


#: Bounds on what a person may type about a session. Generous enough for any
#: real entry; there to refuse typos and nonsense, not to judge training.
MAX_PERCEIVED_EFFORT = 100
MAX_MANUAL_CALORIES_KCAL = 20000
MIN_MANUAL_DISTANCE_KM = Decimal("0.01")
MAX_MANUAL_DISTANCE_KM = Decimal("9999.999")
MAX_SESSION_NOTES_LENGTH = 2000


class WorkoutSession(models.Model):
    class Status(models.TextChoices):
        PLANNED = "planned", "Planned"
        ACTIVE = "active", "Active"
        COMPLETED = "completed", "Completed"

    repbase_user = models.ForeignKey(
        RepbaseUser,
        on_delete=models.CASCADE,
        related_name="workout_sessions",
    )
    workout = models.ForeignKey(
        WorkoutTemplate,
        on_delete=models.SET_NULL,
        related_name="sessions",
        null=True,
        blank=True,
    )
    status = models.CharField(
        max_length=12,
        choices=Status.choices,
        default=Status.PLANNED,
        db_index=True,
    )
    started_at = models.DateTimeField(null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    #: The cardio finisher actually performed after this session's exercises.
    #: Recorded on the session itself so a workout and the cardio that followed
    #: it stay one training session rather than two.
    # Nullable rather than blank: "no finisher" is an absent value, and a
    # null field generates a plain optional in clients instead of a
    # choice-or-empty-string union.
    cardio_machine = models.CharField(
        max_length=20,
        choices=CardioMachine.choices,
        null=True,
        blank=True,
        default=None,
    )
    cardio_seconds = models.PositiveIntegerField(null=True, blank=True)
    #: Optional, read off the machine's own display.
    cardio_distance_km = models.DecimalField(
        max_digits=7,
        decimal_places=3,
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
    )
    #: Apple Health's own identifier, when this session came from there
    #: rather than being recorded in Repbase. Kept so importing the same
    #: workout twice finds the row it already made instead of making another.
    health_external_id = models.CharField(
        max_length=64,
        null=True,
        blank=True,
        db_index=True,
    )
    #: Distance as Health reported it.
    #:
    #: Separate from route_distance_km, which Repbase computes from GPS points
    #: an imported workout does not have, and from cardio_distance_km, which is
    #: read off a machine display and belongs to a finisher rather than to the
    #: session itself.
    health_distance_km = models.DecimalField(
        max_digits=7,
        decimal_places=3,
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
    )
    #: How far this session actually covered, whatever the source.
    #:
    #: route_distance_km computes the same thing from the stored track, but it
    #: is a Python property and cannot be summed in SQL. Gear mileage is a sum
    #: over every session a shoe or bike was used for, so it needs a column.
    #: Written when a track is uploaded or a workout is imported, and left null
    #: for a session that recorded no distance at all.
    recorded_distance_km = models.DecimalField(
        max_digits=8,
        decimal_places=3,
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
    )
    #: Every value derived from the GPS track, worked out once when the points
    #: arrive. See TrackValue for why. Null means no track has been uploaded,
    #: or the summary predates this column, in which case the values are
    #: computed from the points as before.
    route_summary = models.JSONField(null=True, blank=True, editable=False)
    #: The shoe or bike used. Null when the user did not say.
    gear = models.ForeignKey(
        "Gear",
        on_delete=models.SET_NULL,
        related_name="sessions",
        null=True,
        blank=True,
    )

    # What the person said about the session, as opposed to what was
    # recorded. Every one of these is typed in -- after a live session ends
    # ("How hard was it?") or when logging one after the fact -- and none is
    # ever measured, so nothing here may be presented as a reading.

    #: How hard it felt, 0 to 100, in the person's own judgement.
    perceived_effort = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        validators=[MinValueValidator(0), MaxValueValidator(MAX_PERCEIVED_EFFORT)],
    )
    #: Calories the person entered, from a machine display or a guess. Never
    #: measured and never estimated by Repbase; it is shown as their number.
    manual_calories_kcal = models.PositiveIntegerField(
        null=True,
        blank=True,
        validators=[MinValueValidator(1), MaxValueValidator(MAX_MANUAL_CALORIES_KCAL)],
    )
    #: A distance the person typed in.
    #:
    #: The third source of a distance, beside route_distance_km (worked out
    #: from GPS) and health_distance_km (reported by Apple Health), and the
    #: least trusted of the three: when a session has either of the others,
    #: that is its recorded distance and this is only what the person said.
    #: When it has neither, this is copied into recorded_distance_km so gear
    #: mileage and totals count it; clearing it clears that copy.
    manual_distance_km = models.DecimalField(
        max_digits=7,
        decimal_places=3,
        null=True,
        blank=True,
        validators=[MinValueValidator(MIN_MANUAL_DISTANCE_KM), MaxValueValidator(MAX_MANUAL_DISTANCE_KM)],
    )
    notes = models.TextField(blank=True, max_length=MAX_SESSION_NOTES_LENGTH)
    #: The activity's own values (rounds, a yoga style, the pool length), as
    #: `core.activities` allows for the workout's activity. Person-entered
    #: only; nothing derived from a recording is ever written here.
    activity_details = models.JSONField(default=dict, blank=True)
    #: Logged after the fact, with its times and values typed in, rather than
    #: recorded live. Set by `/sessions/log/` and never changed afterwards.
    is_manual_entry = models.BooleanField(default=False)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("-created_at",)
        constraints = [
            models.UniqueConstraint(
                fields=("repbase_user", "health_external_id"),
                condition=models.Q(health_external_id__isnull=False),
                name="unique_health_workout_per_user",
            )
        ]

    def clean(self):
        if self.started_at and self.ended_at and self.ended_at < self.started_at:
            raise ValidationError({"ended_at": "End time cannot be before start time."})

    @property
    def duration_seconds(self):
        if self.started_at is None or self.ended_at is None:
            return None
        return (self.ended_at - self.started_at).total_seconds()

    @property
    def has_measured_distance(self):
        """Whether GPS or Apple Health supplied this session's distance.

        Zero is not a distance: a track of a phone left on a bench measures
        0 km, and a typed-in distance is the better answer than that.
        """
        if self.health_distance_km:
            return True
        # An unsaved session has no track to read, and asking would raise.
        return self.pk is not None and bool(self.route_distance_km)

    def set_manual_distance(self, value):
        """Write the typed-in distance, and the recorded copy when it is the
        only distance there is. Returns the fields it changed, unsaved.

        A measured distance is never overwritten by a typed one; the typed one
        is still stored, as what the person said.
        """
        self.manual_distance_km = value
        if self.has_measured_distance:
            return ["manual_distance_km"]
        self.recorded_distance_km = value
        return ["manual_distance_km", "recorded_distance_km"]

    #: The values TrackValue stores, and the only ones that actually need the
    #: points. Pace, average speed and moving pace are arithmetic on these, so
    #: they cost nothing once these are known and are not stored twice.
    ROUTE_SUMMARY_FIELDS = (
        "route_distance_km",
        "route_elapsed_seconds",
        "moving_seconds",
        "max_speed_kmh",
        "elevation_gain_m",
        "elevation_loss_m",
        "splits",
    )

    def recompute_route_summary(self):
        """Work the track-derived values out from the points and keep them.

        Call this after changing a session's points, on an instance loaded
        for the purpose. It does not save; the caller decides what else to
        write in the same statement.

        The summary is cleared first because the values read it when it is
        there -- leaving the old one in place would recompute nothing and
        store what was already stored.
        """
        self.route_summary = None
        self._forget_track_values()
        self.route_summary = {
            field: getattr(self, field) for field in self.ROUTE_SUMMARY_FIELDS
        }
        # Read again from the summary rather than from the points, so one
        # instance cannot hold two answers to the same question.
        self._forget_track_values()
        return self.route_summary

    def refresh_from_db(self, using=None, fields=None, **kwargs):
        """Re-reading the row must also forget what was derived from it.

        The track values cache on the instance, so without this a session
        refreshed after its points changed keeps answering with the old
        distance -- and refresh_from_db is exactly what somebody reaches for
        when they want current values. The route upload already re-fetches a
        fresh instance, so this is not load-bearing there; it is here because
        the next caller will assume refreshing refreshes everything, and they
        should be right.
        """
        super().refresh_from_db(using=using, fields=fields, **kwargs)
        self._forget_track_values()

    def _forget_track_values(self):
        for field in self.ROUTE_SUMMARY_FIELDS:
            self.__dict__.pop(field, None)
        # The three that are derived from them, cached the ordinary way.
        for field in (
            "pace_seconds_per_km",
            "average_speed_kmh",
            "moving_pace_seconds_per_km",
        ):
            self.__dict__.pop(field, None)

    @TrackValue
    def route_distance_km(self):
        """Distance along the recorded GPS route.

        Computed here rather than on the device so every client reports the
        same number for the same track. Returns None when the session has no
        usable route.

        Cached per instance, along with the other track-derived values below,
        because three of them ask for this one: pace, average speed and moving
        pace each read route_distance_km, so serialising a single session ran
        this loop four times over every point in the track. The session list
        prefetches route_points and serialises fifty at a time, which made it
        four haversine passes per session per page for one number that does
        not change while the object is alive.

        Anything that adds points has to work on a freshly loaded session, not
        one whose properties have already been read. The upload endpoint does
        exactly that -- it re-fetches under select_for_update inside the
        transaction -- which is what makes this safe.
        """
        points = list(self.route_points.all())
        if len(points) < 2:
            return None

        total = 0.0
        for previous, current in zip(points, points[1:]):
            # Skip steps the device recorded while stationary. A phone's
            # position keeps drifting a few meters between fixes when it is
            # not moving, and summing that adds distance the user never
            # covered. The speed reading is the reliable way to tell them
            # apart; steps without one are counted, as before.
            if current.speed_mps is not None:
                if float(current.speed_mps) < MOVING_SPEED_FLOOR_MPS:
                    continue

            total += haversine_km(
                float(previous.latitude),
                float(previous.longitude),
                float(current.latitude),
                float(current.longitude),
            )
        return round(total, 3)

    @TrackValue
    def route_elapsed_seconds(self):
        """Time spanned by the recorded track itself.

        Used in place of the session's wall clock for anything derived from
        the route, so distance and time always describe the same stretch of
        activity. Time before the first fix or after the last one belongs to
        the session, not to the route.
        """
        points = list(self.route_points.all())
        if len(points) < 2:
            return None
        span = (points[-1].recorded_at - points[0].recorded_at).total_seconds()
        return round(span, 2) if span > 0 else None

    @cached_property
    def pace_seconds_per_km(self):
        """Average pace across the recorded route, in seconds per kilometer."""
        distance = self.route_distance_km
        elapsed = self.route_elapsed_seconds
        if not distance or not elapsed:
            return None
        return round(elapsed / distance, 2)

    @cached_property
    def average_speed_kmh(self):
        """Average speed across the recorded route, including any stops."""
        distance = self.route_distance_km
        elapsed = self.route_elapsed_seconds
        if not distance or not elapsed:
            return None
        return round(distance / (elapsed / 3600), 2)

    @TrackValue
    def moving_seconds(self):
        """Time spent actually moving, ignoring stops.

        Anything slower than a slow walk counts as stopped, so waiting at a
        crossing does not drag the reported pace down.
        """
        points = list(self.route_points.all())
        if len(points) < 2:
            return None

        total = 0.0
        for previous, current in zip(points, points[1:]):
            gap = (current.recorded_at - previous.recorded_at).total_seconds()
            if gap <= 0 or gap > MAX_ROUTE_GAP_SECONDS:
                continue
            step_km = haversine_km(
                float(previous.latitude),
                float(previous.longitude),
                float(current.latitude),
                float(current.longitude),
            )
            if step_km / (gap / 3600) >= MOVING_SPEED_FLOOR_KMH:
                total += gap
        return round(total, 2)

    @cached_property
    def moving_pace_seconds_per_km(self):
        """Pace over moving time only — the number a runner compares."""
        distance = self.route_distance_km
        moving = self.moving_seconds
        if not distance or not moving:
            return None
        return round(moving / distance, 2)

    def personal_records(self):
        """Bests set during this session that beat everything logged before it.

        Two kinds are reported. The heaviest single lift is what a lifter
        usually means by a record, and the estimated one-rep max catches
        progress the raw weight misses: five reps at 80 kg beats one at 85,
        but only the estimate shows it.

        Warm-ups are left out on both sides of the comparison. A warm-up is
        light on purpose, so it cannot be a record -- and it must not be the
        bar a record has to clear either, or a heavy single someone labelled a
        warm-up months ago would quietly stop every real best after it from
        counting. Drop sets and sets to failure are working sets and count.
        """
        if self.status != WorkoutSession.Status.COMPLETED:
            return []

        cutoff = self.ended_at or timezone.now()
        records = []

        for session_exercise in self.session_exercises.select_related("exercise"):
            performed = [
                entry
                for entry in session_exercise.sets.all()
                if entry.weight_kg is not None
                and entry.reps
                and entry.completed_at is not None
                and entry.set_type != SetType.WARMUP
            ]
            if not performed:
                continue

            # Everything logged for this exercise before this session. Earlier
            # sets from this same session are excluded, so a session cannot
            # beat itself and report two records for one lift.
            history = SetEntry.objects.filter(
                session_exercise__exercise=session_exercise.exercise,
                session_exercise__session__repbase_user=self.repbase_user,
                completed_at__isnull=False,
                completed_at__lt=cutoff,
                weight_kg__isnull=False,
                reps__isnull=False,
            ).exclude(session_exercise__session=self).exclude(
                set_type=SetType.WARMUP
            )

            heaviest = max(performed, key=lambda entry: entry.weight_kg)
            previous_heaviest = history.aggregate(
                best=models.Max("weight_kg")
            )["best"]

            if (
                previous_heaviest is None
                or heaviest.weight_kg > previous_heaviest
            ):
                records.append(
                    {
                        "exercise": session_exercise.exercise_id,
                        "exercise_name": session_exercise.exercise.name,
                        "kind": "heaviest_weight",
                        "value": float(heaviest.weight_kg),
                        "previous_value": (
                            float(previous_heaviest)
                            if previous_heaviest is not None
                            else None
                        ),
                        "reps": heaviest.reps,
                    }
                )

            best = max(
                (
                    (estimated_one_rep_max(entry.weight_kg, entry.reps), entry)
                    for entry in performed
                ),
                key=lambda pair: pair[0] or 0,
                default=(None, None),
            )
            estimate, entry = best
            if estimate is None:
                continue

            previous_estimate = max(
                (
                    value
                    for value in (
                        estimated_one_rep_max(item.weight_kg, item.reps)
                        for item in history
                    )
                    if value is not None
                ),
                default=None,
            )

            # A hair above the previous best is rounding, not a record.
            if previous_estimate is None or estimate > previous_estimate + 0.05:
                records.append(
                    {
                        "exercise": session_exercise.exercise_id,
                        "exercise_name": session_exercise.exercise.name,
                        "kind": "best_estimated_1rm",
                        "value": round(estimate, 1),
                        "previous_value": (
                            round(previous_estimate, 1)
                            if previous_estimate is not None
                            else None
                        ),
                        "reps": entry.reps,
                    }
                )

        return records

    @TrackValue
    def elevation_gain_m(self):
        """Total height climbed, ignoring GPS drift.

        Only the ascents are summed, which is how climbing is normally
        reported: a hill counts once going up, not again coming down.
        """
        altitudes = self._smoothed_altitudes()
        if altitudes is None:
            return None

        return round(_accumulate(altitudes, ascending=True), 1)

    @TrackValue
    def elevation_loss_m(self):
        """Total height descended, as a positive number."""
        altitudes = self._smoothed_altitudes()
        if altitudes is None:
            return None

        return round(_accumulate(altitudes, ascending=False), 1)

    def _smoothed_altitudes(self):
        """Altitude readings with the sample-to-sample wobble averaged out."""
        raw = [
            float(point.altitude_m)
            for point in self.route_points.all()
            if point.altitude_m is not None
        ]
        if len(raw) < 2:
            return None
        return smoothed(raw)

    @TrackValue
    def max_speed_kmh(self):
        """Fastest speed reached, from the device's own speed readings."""
        speeds = [
            float(point.speed_mps)
            for point in self.route_points.all()
            if point.speed_mps is not None
        ]
        if not speeds:
            return None
        return round(max(speeds) * 3.6, 2)

    @TrackValue
    def splits(self):
        """Time taken for each mile, in order.

        The per-mile breakdown is what shows whether a run was even or started
        too fast, which a single average cannot.

        Distances are stored in kilometres throughout; the boundary is a mile
        because that is the unit the app reads in, and a split has to be cut
        where it will be shown or the numbers describe a run nobody did.
        """
        points = list(self.route_points.all())
        if len(points) < 2:
            return []

        splits = []
        total_km = 0.0
        next_boundary = MILE_KM
        split_start = points[0].recorded_at

        for previous, current in zip(points, points[1:]):
            step_km = haversine_km(
                float(previous.latitude),
                float(previous.longitude),
                float(current.latitude),
                float(current.longitude),
            )
            if step_km <= 0:
                continue

            step_seconds = (current.recorded_at - previous.recorded_at).total_seconds()
            step_start_km = total_km
            total_km += step_km

            # A single step can span more than one kilometer, so close out
            # every boundary it crosses, interpolating the moment of each.
            while total_km >= next_boundary:
                fraction = (next_boundary - step_start_km) / step_km
                boundary_time = previous.recorded_at + timedelta(
                    seconds=step_seconds * fraction
                )
                splits.append(
                    {
                        "number": len(splits) + 1,
                        "seconds": round(
                            (boundary_time - split_start).total_seconds(), 2
                        ),
                        "distance_km": round(MILE_KM, 6),
                    }
                )
                split_start = boundary_time
                next_boundary += MILE_KM

        # Whatever is left after the last whole mile is still part of the run.
        # Dropping it would hide the finish of anything that does not end
        # exactly on a mile, which is almost every run.
        remainder = total_km - (next_boundary - MILE_KM)
        if remainder >= 0.01:
            splits.append(
                {
                    "number": len(splits) + 1,
                    "seconds": round(
                        (points[-1].recorded_at - split_start).total_seconds(), 2
                    ),
                    "distance_km": round(remainder, 3),
                }
            )

        return splits

    def __str__(self):
        return f"{self.repbase_user} - {self.created_at:%Y-%m-%d}"


class SessionExercise(models.Model):
    session = models.ForeignKey(
        WorkoutSession,
        on_delete=models.CASCADE,
        related_name="session_exercises",
    )
    exercise = models.ForeignKey(
        Exercise,
        on_delete=models.PROTECT,
        related_name="session_entries",
    )
    order = models.PositiveIntegerField(default=1)
    notes = models.CharField(max_length=300, blank=True)
    #: Immutable provenance rather than a FK: deleting the saved plan must not
    #: change a recorded session. Null denotes an unknown historical source.
    workout_exercise_id = models.PositiveBigIntegerField(null=True, blank=True)
    #: Null means historical/unknown; [] means known to have no planned sets.
    planned_sets = models.JSONField(null=True, blank=True)
    rest_seconds = models.PositiveIntegerField(null=True, blank=True)
    superset_group = models.PositiveSmallIntegerField(null=True, blank=True)

    class Meta:
        ordering = ("order", "id")
        constraints = [
            models.UniqueConstraint(
                fields=("session", "order"),
                name="unique_exercise_order_per_session",
            )
        ]

    def __str__(self):
        return f"{self.session}: {self.exercise}"


class SetEntry(models.Model):
    session_exercise = models.ForeignKey(
        SessionExercise,
        on_delete=models.CASCADE,
        related_name="sets",
    )
    set_number = models.PositiveIntegerField()
    weight_kg = models.DecimalField(
        max_digits=7,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[positive_decimal],
    )
    reps = models.PositiveIntegerField(null=True, blank=True)
    #: Distance covered, for running/biking/swimming efforts. Stored in
    #: kilometers like every other measurement; clients convert for display
    #: according to the owner's unit_preference. Null for lifting sets.
    distance_km = models.DecimalField(
        max_digits=7,
        decimal_places=3,
        null=True,
        blank=True,
        validators=[positive_decimal],
    )
    completed_at = models.DateTimeField(null=True, blank=True)
    #: Warm-up, drop set, to failure, or an ordinary working set.
    #:
    #: Defaulted rather than nullable: every set logged before this existed
    #: was a working set as far as anything reading it was concerned, and an
    #: old client that never sends the field is still logging one. So
    #: "normal" is not a guess about those rows, it is what they always meant.
    #:
    #: Only a warm-up changes what the server does with a set; see `SetType`.
    set_type = models.CharField(
        max_length=10,
        choices=SetType.choices,
        default=SetType.NORMAL,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("set_number", "id")
        constraints = [
            models.UniqueConstraint(
                fields=("session_exercise", "set_number"),
                name="unique_set_number_per_session_exercise",
            )
        ]

    def __str__(self):
        return f"{self.session_exercise} set {self.set_number}"


#: A set that recorded something: a weight or a rep count.
#:
#: The same test `logged_set_count` and the session list's `logged_set_total`
#: apply, written once without a lookup prefix so it can be used from the set
#: itself. A set row can exist with neither -- made and never filled in -- and
#: one of those is not training.
RECORDED_SET = models.Q(weight_kg__isnull=False) | models.Q(reps__isnull=False)


#: A session whose workout's activity is counted by time or distance rather
#: than by sets -- `core.activities.counts_by_time`, in SQL.
#:
#: The second half is for a workout whose activity is blank or not one this
#: server knows, which is then counted as its `workout_type` always was. A
#: session with no workout matches neither half, and so is counted by sets,
#: which is also what it always was.
COUNTS_BY_TIME = models.Q(workout__activity__in=TIMED_ACTIVITIES) | (
    models.Q(workout__workout_type__in=TIMED_FAMILIES)
    & ~models.Q(workout__activity__in=list(ACTIVITIES))
)

#: A session that took time or covered ground: what a tennis match or a run
#: has to show for itself, having no sets. Any distance counts, whichever
#: source it came from; `recorded_distance_km` already holds a GPS, Health or
#: lone typed-in distance, and the typed one is asked separately so a session
#: whose measured distance was zero still counts what the person entered.
TOOK_TIME_OR_DISTANCE = (
    models.Q(ended_at__gt=models.F("started_at"))
    | models.Q(recorded_distance_km__gt=0)
    | models.Q(manual_distance_km__gt=0)
)


def performed_sessions():
    """Finished sessions that trained, each with when it was performed.

    "Finished" is not enough. A session is finished by tapping Finish, not by
    logging anything, so a completed session can hold nothing at all -- and a
    workout opened and abandoned yesterday has not been *done* yesterday.

    What a session has to show for itself depends on its activity
    (`core.activities`). A strength session counts only when at least one of
    its sets recorded something (`RECORDED_SET`; a warm-up is a logged set and
    counts here like any other). A distance or session activity -- a run, a
    tennis match -- logs no sets, so it counts when it took any time or
    covered any distance (`TOOK_TIME_OR_DISTANCE`). This is the same rule
    `TrainingStatsView` applies row by row.

    The profile is worked out with a CASE rather than by negating
    `COUNTS_BY_TIME`: the workout is a nullable join, and a NOT over a NULL
    comparison is NULL rather than true, which would quietly drop every
    session whose workout was deleted instead of counting it by its sets.

    `performed_at` is when it ended, or when it started for the rare finished
    session with no end time. Newest first, so `[:1]` of this filtered to one
    workout is the last time that workout was performed. Used both as a
    subquery for a whole page of workouts and on its own for one.
    """
    has_recorded_set = models.Exists(
        SetEntry.objects.filter(
            RECORDED_SET, session_exercise__session=models.OuterRef("pk")
        )
    )
    return (
        WorkoutSession.objects.filter(status=WorkoutSession.Status.COMPLETED)
        .annotate(
            counts_by_time=models.Case(
                models.When(COUNTS_BY_TIME, then=models.Value(True)),
                default=models.Value(False),
                output_field=models.BooleanField(),
            )
        )
        .filter(
            (models.Q(counts_by_time=True) & TOOK_TIME_OR_DISTANCE)
            | (models.Q(counts_by_time=False) & has_recorded_set)
            | models.Q(health_summary__duration_seconds__gt=0)
        )
        .annotate(performed_at=Coalesce("ended_at", "started_at"))
        .filter(performed_at__isnull=False)
        .order_by("-performed_at", "-pk")
    )


class SessionRoutePoint(models.Model):
    """One GPS fix recorded during a session.

    Points are stored raw and ordered by time; the session derives distance
    and pace from them so the numbers never depend on the device.
    """

    session = models.ForeignKey(
        WorkoutSession,
        on_delete=models.CASCADE,
        related_name="route_points",
    )
    latitude = models.DecimalField(
        max_digits=9,
        decimal_places=6,
        validators=[MinValueValidator(-90), MaxValueValidator(90)],
    )
    longitude = models.DecimalField(
        max_digits=9,
        decimal_places=6,
        validators=[MinValueValidator(-180), MaxValueValidator(180)],
    )
    recorded_at = models.DateTimeField(db_index=True)
    #: Instantaneous speed reported by the device, in meters per second.
    #: Read from the GPS Doppler shift rather than derived from consecutive
    #: positions, so it does not accumulate positional error. Null when the
    #: device could not determine it.
    speed_mps = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
    )
    #: Height above sea level in meters, as reported by the device. Null when
    #: no vertical fix was available, which is common indoors.
    altitude_m = models.DecimalField(
        max_digits=7,
        decimal_places=2,
        null=True,
        blank=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("recorded_at", "id")

    def __str__(self):
        return f"{self.session_id} @ {self.latitude},{self.longitude}"


class BodyWeightEntry(models.Model):
    owner = models.ForeignKey(
        RepbaseUser,
        on_delete=models.CASCADE,
        related_name="body_weight_entries",
    )
    weight_kg = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        validators=[positive_decimal],
    )
    recorded_at = models.DateTimeField(default=timezone.now, db_index=True)
    notes = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("-recorded_at", "-id")

    def __str__(self):
        return f"{self.owner}: {self.weight_kg} kg"


def week_start_for(value):
    """The Monday of the week containing ``value``.

    Weeks are Monday-first throughout Repbase; the iOS week strip runs Monday
    to Sunday, so the server has to agree or a rule would land a day out.
    """
    return value - timedelta(days=value.weekday())


class WorkoutRecurrence(models.Model):
    """A workout that repeats on the same weekday, week after week.

    A rule covers the half-open range of weeks ``[effective_from,
    effective_until)``, both Mondays. Changing a plan never rewrites the past:
    it closes the rule in force at the current week and opens a new one, so
    weeks that already happened keep resolving through whatever was planned
    then. A finished week is a record of what was actually trained, and the
    progress charts read it as such.
    """

    class Weekday(models.IntegerChoices):
        MONDAY = 0, "Monday"
        TUESDAY = 1, "Tuesday"
        WEDNESDAY = 2, "Wednesday"
        THURSDAY = 3, "Thursday"
        FRIDAY = 4, "Friday"
        SATURDAY = 5, "Saturday"
        SUNDAY = 6, "Sunday"

    owner = models.ForeignKey(
        RepbaseUser,
        on_delete=models.CASCADE,
        related_name="workout_recurrences",
    )
    workout = models.ForeignKey(
        WorkoutTemplate,
        on_delete=models.CASCADE,
        related_name="recurrences",
    )
    #: Matches ``date.weekday()``: Monday is 0.
    weekday = models.PositiveSmallIntegerField(choices=Weekday.choices)
    #: Monday of the first week this rule applies to. The server always sets
    #: this to the current week, so a rule can never reach backwards.
    effective_from = models.DateField(db_index=True)
    #: Monday of the first week it no longer applies; null while it still runs.
    effective_until = models.DateField(null=True, blank=True, db_index=True)
    #: Monday of the latest week already turned into schedule rows. Without
    #: this, a workout the user deleted from a planned week would reappear the
    #: next time the week was loaded.
    materialized_through = models.DateField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("weekday", "id")
        constraints = [
            models.UniqueConstraint(
                fields=("owner", "workout", "weekday"),
                condition=models.Q(effective_until__isnull=True),
                name="unique_open_recurrence_per_weekday",
            )
        ]

    def __str__(self):
        return f"{self.get_weekday_display()}s: {self.workout}"

    def covers(self, week_start):
        """Whether this rule is in force for the week beginning ``week_start``."""
        if week_start < self.effective_from:
            return False
        return self.effective_until is None or week_start < self.effective_until

    def date_in(self, week_start):
        """The date this rule falls on in the week beginning ``week_start``."""
        return week_start + timedelta(days=self.weekday)

    def weeks_to_plan(self, week_start, current_week):
        """Mondays this rule still owes schedule rows for, up to ``week_start``.

        Starts no earlier than the current week, so weeks the user missed stay
        empty rather than filling in retroactively, and no earlier than the
        week after the last one already planned, so a deleted workout does not
        come back.
        """
        monday = max(self.effective_from, current_week)
        if self.materialized_through is not None:
            monday = max(monday, self.materialized_through + timedelta(days=7))
        while monday <= week_start:
            yield monday
            monday += timedelta(days=7)


def plan_recurring_week(owner, week_start, today):
    """Turn every recurrence in force into schedule rows for one week.

    Returns the schedules created. A week that has already finished is left
    alone: it is a record of what was trained, not a plan still to fill in.
    """
    current_week = week_start_for(today)
    if week_start < current_week:
        return []
    # Every Monday from now to `week_start` is planned, so a week years ahead
    # was every week in between. Past the horizon there is nothing to write.
    if week_start > today + timedelta(days=PLAN_AHEAD_LIMIT_DAYS):
        return []

    created = []
    recurrences = WorkoutRecurrence.objects.filter(owner=owner).select_related(
        "workout"
    )
    for rule in recurrences:
        planned_through = rule.materialized_through
        for monday in rule.weeks_to_plan(week_start, current_week):
            planned_through = monday
            if not rule.covers(monday):
                continue
            schedule, was_created = WorkoutSchedule.objects.get_or_create(
                owner=owner,
                workout=rule.workout,
                scheduled_date=rule.date_in(monday),
                defaults={"source_recurrence": rule},
            )
            if was_created:
                created.append(schedule)
        if planned_through != rule.materialized_through:
            rule.materialized_through = planned_through
            rule.save(update_fields=["materialized_through", "updated_at"])
    return created


class PlannerCategory(models.TextChoices):
    """What a planned item is for.

    Deliberately a short, fixed list: the point is to let a day be read at a
    glance, which a free-text label would not do.

    Tasks and events draw from different halves of it. A task is sorted by
    what kind of doing it is, an event by what kind of occasion it is, and
    offering "habit" while planning a holiday helps nobody. ``OTHER`` is the
    one both share.
    """

    # Tasks: kinds of doing.
    HABIT = "habit", "Habit"
    WORKOUT = "workout", "Workout"
    ERRAND = "errand", "Errand"
    STUDY = "study", "Study"
    SLEEP = "sleep", "Sleep"
    HEALTH = "health", "Health"
    WORK = "work", "Work"
    HOME = "home", "Home"

    # Events: kinds of occasion.
    BIRTHDAY = "birthday", "Birthday"
    HOLIDAY = "holiday", "Holiday"
    APPOINTMENT = "appointment", "Appointment"
    MEETING = "meeting", "Meeting"
    TRAVEL = "travel", "Travel"
    SOCIAL = "social", "Social"

    OTHER = "other", "Other"


#: Which categories each kind of entry may carry. Enforced in the
#: serializer so a mismatch is a 400 rather than a row nothing can display
#: sensibly.
TASK_CATEGORIES = frozenset(
    {
        PlannerCategory.HABIT,
        PlannerCategory.WORKOUT,
        PlannerCategory.ERRAND,
        PlannerCategory.STUDY,
        PlannerCategory.SLEEP,
        PlannerCategory.HEALTH,
        PlannerCategory.WORK,
        PlannerCategory.HOME,
        PlannerCategory.OTHER,
    }
)

EVENT_CATEGORIES = frozenset(
    {
        PlannerCategory.BIRTHDAY,
        PlannerCategory.HOLIDAY,
        PlannerCategory.APPOINTMENT,
        PlannerCategory.MEETING,
        PlannerCategory.TRAVEL,
        PlannerCategory.SOCIAL,
        PlannerCategory.OTHER,
    }
)


#: The shortest and longest a planned block may run.
#:
#: Five minutes because a grid cannot draw less and still be read. A full day
#: because past that it stops being one item on one day and becomes a span,
#: which this model does not describe. A block may still cross midnight -- a
#: party at 23:00 is a real thing to plan -- and is simply drawn to the bottom
#: of its own day.
MIN_PLANNER_DURATION_MINUTES = 5
MAX_PLANNER_DURATION_MINUTES = 1440

#: How far ahead a rotation writes schedule rows when it is saved or switched
#: to.
#:
#: Eight weeks: long enough that the calendar looks planned rather than empty
#: the moment you scroll, short enough that switching rotations does not have
#: to unpick half a year. `plan-ahead` extends it on request.
CYCLE_MATERIALIZE_DAYS = 56

#: High first, normal next, low last.
#:
#: An expression rather than a stored integer so the API can keep sending a
#: word. A number would have to be mapped back to one at both ends, and the
#: mapping would be the thing to get out of step.
PRIORITY_RANK = models.Case(
    models.When(priority="high", then=models.Value(0)),
    models.When(priority="normal", then=models.Value(1)),
    default=models.Value(2),
    output_field=models.IntegerField(),
)


class PlannerEntry(models.Model):
    """Something the user has planned for a day.

    A **task** is finished or not, and carries a checkbox. An **event** simply
    happens at a time and is never completed. They share a row because a day is
    read as one list, and separating them would mean merging two paginated
    feeds to draw it.
    """

    class Kind(models.TextChoices):
        TASK = "task", "Task"
        EVENT = "event", "Event"

    class Color(models.TextChoices):
        CORAL = "coral", "Coral"
        AMBER = "amber", "Amber"
        SAGE = "sage", "Sage"
        TEAL = "teal", "Teal"
        SKY = "sky", "Sky"
        LAVENDER = "lavender", "Lavender"
        ROSE = "rose", "Rose"
        SLATE = "slate", "Slate"

    class Priority(models.TextChoices):
        """How much this one matters, relative to the rest of its day.

        Three levels rather than a flag, because "not urgent" is a real
        answer and folding it into NORMAL would make the two indistinguishable
        once a day fills up. NORMAL is the default: a priority nobody chose
        should not push anything around.
        """

        LOW = "low", "Low"
        NORMAL = "normal", "Normal"
        HIGH = "high", "High"

    owner = models.ForeignKey(
        RepbaseUser,
        on_delete=models.CASCADE,
        related_name="planner_entries",
    )
    kind = models.CharField(max_length=10, choices=Kind.choices, default=Kind.TASK)
    title = models.CharField(max_length=150)
    category = models.CharField(
        max_length=20,
        choices=PlannerCategory.choices,
        default=PlannerCategory.OTHER,
    )
    #: Sorts the day rather than decorating it -- see ``PRIORITY_RANK``.
    priority = models.CharField(
        max_length=10,
        choices=Priority.choices,
        default=Priority.NORMAL,
    )
    scheduled_date = models.DateField(db_index=True)
    #: When it needs to be done. Null means the day is enough.
    scheduled_time = models.TimeField(null=True, blank=True)
    color = models.CharField(max_length=12, choices=Color.choices, blank=True, default="")
    # A wall-clock time plus its IANA zone, not a fixed UTC interval. Keeping
    # the zone on the entry means changing a profile's zone does not silently
    # move an existing appointment or its later occurrences.
    scheduling_timezone = models.CharField(max_length=64, blank=True, default="")
    #: How long it runs, in minutes. Null is the ordinary case: a reminder has
    #: a moment, not a length. Set, it is what a calendar blocks out.
    #:
    #: Meaningless without a start, so the constraint below refuses one --
    #: "an hour long, at no particular time" describes nothing.
    duration_minutes = models.PositiveSmallIntegerField(null=True, blank=True)
    #: Set when a task is ticked off, cleared when it is unticked. Kept as a
    #: timestamp rather than a flag so "when did I do this" stays answerable.
    completed_at = models.DateTimeField(null=True, blank=True)
    #: A workout task can stand for a workout the user already has, which is
    #: what connects this page to the workout page. Nullable: most entries have
    #: nothing to do with training.
    workout = models.ForeignKey(
        WorkoutTemplate,
        on_delete=models.SET_NULL,
        related_name="planner_entries",
        null=True,
        blank=True,
    )
    #: The scheduled day this task stands for, so the calendar and Training
    #: change together: see `core.schedule_sync`. Written by the server --
    #: when sync-planner creates or adopts a day's task, and when a workout
    #: task is written on the calendar -- never by a client.
    source_schedule = models.ForeignKey(
        WorkoutSchedule,
        on_delete=remove_unfinished_generated_tasks,
        related_name="generated_planner_entries",
        null=True,
        blank=True,
        editable=False,
    )
    notes = models.CharField(max_length=300, blank=True)
    #: The task this one is a step of, or null for a task standing on its own.
    #:
    #: One level only. A subtask cannot itself have subtasks, which the
    #: ``subtasks_are_one_level_deep`` constraint below guarantees rather than
    #: trusting every writer to check. Deleting a parent takes its steps with
    #: it: a step of nothing is not a task anybody wrote.
    parent = models.ForeignKey(
        "self",
        on_delete=models.CASCADE,
        related_name="subtasks",
        null=True,
        blank=True,
    )
    #: The repeat that wrote this day's copy, when one did.
    #:
    #: The row stays an ordinary task: it is ticked, edited and deleted on its
    #: own day like any other, and only "this and the rest" reaches back to the
    #: rule. Nulled rather than cascaded when a rule ends, so days already
    #: written stay on the calendar somebody planned them on.
    recurrence = models.ForeignKey(
        "PlannerRecurrence",
        on_delete=models.SET_NULL,
        related_name="entries",
        null=True,
        blank=True,
    )
    # Original occurrence identity. Unlike scheduled_date this never changes
    # when one occurrence is moved. Series grants and private exceptions use
    # it so moving an event cannot accidentally grant access to another day.
    recurrence_date = models.DateField(null=True, blank=True, editable=False)
    #: True on a task that is itself a step of another.
    #:
    #: Denormalised from ``parent_id`` so the one-level rule can be a database
    #: constraint: a check constraint cannot follow a foreign key to ask
    #: whether the parent has a parent. Kept in step in ``save``, and the
    #: constraint refuses any row where the two disagree, so a writer that
    #: sets one without the other fails loudly rather than opening a hole.
    is_subtask = models.BooleanField(default=False, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def save(self, *args, **kwargs):
        # Derived, never supplied. Doing it here rather than in the serializer
        # keeps it true for the admin, for a data migration, and for a shell
        # session, which is the point of the constraint that reads it.
        self.is_subtask = self.parent_id is not None
        if "update_fields" in kwargs and kwargs["update_fields"] is not None:
            fields = set(kwargs["update_fields"])
            if "parent" in fields or "parent_id" in fields:
                fields.add("is_subtask")
                kwargs["update_fields"] = tuple(fields)
        super().save(*args, **kwargs)

    class Meta:
        # Within a day: what matters first, then untimed before timed, then by
        # time -- a day reads as "this first, then these at some point, then
        # these at these hours".
        #
        # Priority outranks the clock on purpose. A high-priority task is
        # meant to be the first thing read whatever time was put on it, and
        # ordering by time first would bury it under the morning.
        ordering = ("scheduled_date", PRIORITY_RANK, "scheduled_time", "id")
        indexes = [
            models.Index(fields=("owner", "scheduled_date")),
            models.Index(fields=("recurrence", "recurrence_date"), name="planner_occurrence_identity"),
            models.Index(fields=("recurrence", "scheduled_date"), name="planner_shared_date"),
        ]
        constraints = [
            # One task per workout per day. The app puts a scheduled workout on
            # the calendar automatically, and a client that could not see the
            # entry it had already made added another on every launch --
            # seventeen rows for one Tuesday before anyone noticed. Careful
            # client code was what failed; this is the guarantee that does not
            # depend on it.
            #
            # Conditional, because the rule is about workout tasks only. Two
            # hand-written tasks on one day are ordinary, and an event that
            # happens to name the same workout is a different kind of thing.
            models.UniqueConstraint(
                fields=("owner", "workout", "scheduled_date"),
                condition=models.Q(kind="task", workout__isnull=False),
                name="unique_workout_task_per_day",
            ),
            # A length with no start is not a block, it is a number. Guaranteed
            # here rather than only in the serializer, because the pair has to
            # stay true however the row was written.
            models.CheckConstraint(
                condition=(
                    models.Q(duration_minutes__isnull=True)
                    | models.Q(scheduled_time__isnull=False)
                ),
                name="duration_needs_a_start_time",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(duration_minutes__isnull=True)
                    | models.Q(
                        duration_minutes__gte=MIN_PLANNER_DURATION_MINUTES,
                        duration_minutes__lte=MAX_PLANNER_DURATION_MINUTES,
                    )
                ),
                name="duration_within_bounds",
            ),
            # `is_subtask` is derived from `parent_id` and nothing else. The
            # one-level rule is enforced by reading this flag on the parent,
            # so a row where the two disagree would quietly allow a third
            # level. Refused here so it cannot exist however it was written.
            models.CheckConstraint(
                condition=(
                    models.Q(parent__isnull=True, is_subtask=False)
                    | models.Q(parent__isnull=False, is_subtask=True)
                ),
                name="is_subtask_matches_parent",
            ),
            # Only a task can be a step of something. An event happens; it is
            # not work to be broken down, and it carries no checkbox to tick.
            models.CheckConstraint(
                condition=models.Q(parent__isnull=True) | models.Q(kind="task"),
                name="only_tasks_have_parents",
            ),
        ]

    def __str__(self):
        return f"{self.scheduled_date}: {self.title}"

    @property
    def is_complete(self):
        return self.completed_at is not None


#: How far ahead a repeating task is written out. Far enough that a month of
#: calendar is always filled, short enough that ending a repeat does not leave
#: a year of rows to clear. Rows past this appear as the calendar reaches them.
PLANNER_REPEAT_HORIZON_DAYS = 60

#: The furthest ahead anything is written on somebody's behalf -- repeating
#: tasks, rotation days, weekly repeats -- however far ahead they ask about.
#:
#: Each of those is filled in up to a date the client names, one row per day
#: or week. With no ceiling, one request naming the year 9999 wrote close to
#: three million rows. A year covers every calendar any screen draws; past
#: it, a repeat simply appears as the calendar reaches it.
PLAN_AHEAD_LIMIT_DAYS = 366

#: Repeating tasks still running at once, per account. Each one writes a row
#: a day out to the horizon above, so the count is what bounds the rows a
#: single account can have written for it. Far more than anybody keeps.
MAX_ACTIVE_PLANNER_REPEATS = 100


def plan_ahead_limit(owner):
    """The last day anything is filled in for this person, in their own zone."""
    return today_for(owner) + timedelta(days=PLAN_AHEAD_LIMIT_DAYS)


class PlannerRecurrence(models.Model):
    """A task or event that comes back every so many days.

    The rule is the thing that repeats; the rows it writes are ordinary tasks.
    That is deliberate — a repeating task has to be tickable, editable and
    deletable on its own day like any other, and a row that was really a view
    onto a rule could not be.

    A rule covers the half-open range ``[starts_on, ends_on)``. `ends_on` is
    null while it runs indefinitely, which is the ordinary case: most habits
    have no known last day, and forcing one would be inventing a fact.

    Changing a repeat never rewrites the past. "This and the rest" closes the
    rule at the day being changed and opens a new one, so days already gone
    keep whatever was planned then — the same shape `WorkoutRecurrence` uses,
    and for the same reason.
    """

    owner = models.ForeignKey(
        RepbaseUser,
        on_delete=models.CASCADE,
        related_name="planner_recurrences",
    )
    # A split changes a rule's primary key, never the series' identity.
    series_id = models.UUIDField(default=uuid.uuid4, editable=False, db_index=True)
    kind = models.CharField(max_length=10, choices=PlannerEntry.Kind.choices, default="task")
    color = models.CharField(
        max_length=12, choices=PlannerEntry.Color.choices, blank=True, default=""
    )
    scheduling_timezone = models.CharField(max_length=64, blank=True, default="")
    # Map a moved series' new calendar dates back to their original occurrence
    # dates. A grant beginning on Monday must not grow when that Monday is
    # moved to Sunday. Zero for all legacy rules and new unshifted series.
    identity_offset_days = models.IntegerField(default=0, editable=False)
    workout = models.ForeignKey(
        WorkoutTemplate, on_delete=models.SET_NULL, related_name="planner_recurrences",
        null=True, blank=True,
    )
    #: Every day is 1, every other day 2, and so on.
    interval_days = models.PositiveSmallIntegerField(default=1)
    #: Monday=0 through Sunday=6. Empty preserves interval-based repeats.
    weekdays = models.JSONField(default=list, blank=True)
    starts_on = models.DateField(db_index=True)
    #: The first day it no longer applies. Null while it runs indefinitely.
    ends_on = models.DateField(null=True, blank=True, db_index=True)
    #: The latest day already written out. Without it, a day the user deleted
    #: would reappear the next time the calendar reached it.
    materialized_through = models.DateField(null=True, blank=True)

    # What each day's task looks like. Held here rather than read off the
    # first row, because that row can be edited or deleted and the rule still
    # has to know what to write tomorrow.
    title = models.CharField(max_length=150)
    category = models.CharField(
        max_length=20,
        choices=PlannerCategory.choices,
        default=PlannerCategory.OTHER,
    )
    priority = models.CharField(max_length=10, default="normal")
    scheduled_time = models.TimeField(null=True, blank=True)
    duration_minutes = models.PositiveSmallIntegerField(null=True, blank=True)
    notes = models.CharField(max_length=300, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("starts_on", "id")
        constraints = [
            models.CheckConstraint(
                condition=models.Q(interval_days__gte=1, interval_days__lte=365),
                name="planner_repeat_interval_within_bounds",
            ),
            # A retired rule may have an empty range when its first occurrence
            # was edited with following scope. Retaining it keeps completed
            # history and series identity rather than nulling their foreign key.
            models.CheckConstraint(
                condition=models.Q(ends_on__isnull=True)
                | models.Q(ends_on__gte=models.F("starts_on")),
                name="planner_repeat_ends_after_it_starts",
            ),
        ]

    def __str__(self):
        return f"every {self.interval_days}d: {self.title}"

    def step_titles(self):
        """The steps every day of this repeat starts with, in order."""
        return [step.title for step in self.steps.all()]

    def covers(self, day):
        """Whether this rule writes a task on `day`."""
        if day < self.starts_on:
            return False
        if self.ends_on is not None and day >= self.ends_on:
            return False
        if self.weekdays:
            return day.weekday() in self.weekdays
        return (day - self.starts_on).days % self.interval_days == 0

    def days_through(self, horizon):
        """Every day this rule writes, up to and including `horizon`."""
        if horizon < self.starts_on:
            return
        last = horizon if self.ends_on is None else min(horizon, self.ends_on - timedelta(days=1))
        day = self.starts_on
        while day <= last:
            if self.covers(day):
                yield day
            day += timedelta(days=1 if self.weekdays else self.interval_days)


class PlannerRecurrenceStep(models.Model):
    """A step every day of a repeating task starts with.

    Held on the rule rather than copied off the first day's task, for the same
    reason the rule keeps its own title: that task can be edited or deleted,
    and the rule still has to know what to write tomorrow.

    Each day gets its own `PlannerEntry` steps, so ticking Monday's off leaves
    Tuesday's alone. A checklist you have to redo is the point of a habit.
    """

    recurrence = models.ForeignKey(
        PlannerRecurrence,
        on_delete=models.CASCADE,
        related_name="steps",
    )
    title = models.CharField(max_length=150)
    position = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ("position", "id")

    def __str__(self):
        return self.title


@transaction.atomic
def materialize_planner_repeats(owner, through, *, recurrence_ids=None):
    """Write out every repeating task due on or before `through`.

    Returns the entries created. Idempotent: a day already written, or one the
    user deleted and that `materialized_through` has passed, is not written
    again.
    """
    created = []
    type(owner).objects.select_for_update().get(pk=owner.pk)
    # Whatever the caller asked for, nothing past the horizon: `through`
    # comes from a query parameter, and every day up to it is a row.
    through = min(through, plan_ahead_limit(owner))
    rules = PlannerRecurrence.objects.select_for_update().filter(owner=owner)
    if recurrence_ids is not None:
        rules = rules.filter(pk__in=recurrence_ids)
    rules = rules.prefetch_related("steps")
    for rule in rules:
        if rule.ends_on is not None and rule.ends_on <= rule.starts_on:
            continue
        step_titles = rule.step_titles() if rule.kind == PlannerEntry.Kind.TASK else []
        written_through = rule.materialized_through
        for day in rule.days_through(through):
            # Already dealt with on a previous pass. Skipping rather than
            # re-creating is what lets somebody delete one day of a repeat and
            # have it stay deleted.
            if written_through is not None and day <= written_through:
                continue
            occurrence_identity = day + timedelta(days=rule.identity_offset_days)
            # Workout tasks already on the day are a separate intention. Do
            # not adopt, overwrite or duplicate them just because a repeat
            # reaches that date. The database's workout/day uniqueness rule
            # remains the last line of defence for concurrent writers.
            if rule.kind == PlannerEntry.Kind.TASK and rule.workout_id:
                existing = PlannerEntry.objects.filter(
                    owner=owner, workout_id=rule.workout_id,
                    scheduled_date=day, kind=PlannerEntry.Kind.TASK,
                ).first()
                if existing is not None and (
                    existing.recurrence_id != rule.pk or existing.recurrence_date != occurrence_identity
                ):
                    written_through = day
                    continue
            entry, was_created = PlannerEntry.objects.get_or_create(
                owner=owner,
                recurrence=rule,
                recurrence_date=occurrence_identity,
                parent=None,
                defaults={
                    "scheduled_date": day,
                    "kind": rule.kind,
                    "color": rule.color,
                    "scheduling_timezone": rule.scheduling_timezone,
                    "workout_id": rule.workout_id,
                    "title": rule.title,
                    "category": rule.category,
                    "priority": rule.priority,
                    "scheduled_time": rule.scheduled_time,
                    "duration_minutes": rule.duration_minutes,
                    "notes": rule.notes,
                },
            )
            # Each day gets its own copies, so ticking Monday's steps off
            # leaves Tuesday's waiting. Only on the day the task itself was
            # created: a step somebody deleted from one day must not come back
            # the next time that month is opened.
            if was_created and step_titles:
                PlannerEntry.objects.bulk_create(
                    [
                        PlannerEntry(
                            owner=owner,
                            kind=PlannerEntry.Kind.TASK,
                            title=title,
                            category=rule.category,
                            scheduled_date=day,
                            parent=entry,
                            is_subtask=True,
                        )
                        for title in step_titles
                    ]
                )
            created.append(day)
            written_through = day
        if written_through != rule.materialized_through:
            rule.materialized_through = written_through
            rule.save(update_fields=["materialized_through", "updated_at"])
    return created


def sync_parent_completion(parent, *, now=None):
    """Make a parent task agree with its steps, and say whether it moved.

    The steps are the record of the work; the parent is the heading over
    them. So the heading is derived and never argued with -- the same rule
    the workout tick follows, where the session is the record and the tick
    is the plan's account of it.

    Done when every step is done, and dated by the last of them rather than
    by now, so "when did I finish this" answers with the moment the work
    actually ended. Not done the instant any step is reopened.

    A task with no steps is left alone: it owns its own checkbox.
    """
    if parent is None or parent.pk is None:
        return False

    steps = list(parent.subtasks.all())
    if not steps:
        return False

    finished = [s.completed_at for s in steps if s.completed_at is not None]
    done = len(finished) == len(steps)
    became = max(finished) if done else None

    if parent.completed_at == became:
        return False

    parent.completed_at = became
    # `updated_at` is auto_now, so a plain save carries it; named here because
    # the field list has to include it for that to happen.
    parent.save(update_fields=("completed_at", "updated_at"))
    return True


#: Dropped outright rather than turned into a space, so a possessive matches
#: the same name written without one.
GYM_APOSTROPHES = "'\u2019\u02bc`\u00b4"


def normalize_gym_text(value):
    """A gym's match key: casefolded, punctuation dropped, spaces collapsed.

    "Gold's Gym", "Golds Gym" and "GOLDS  GYM" all reduce to the same thing,
    which is what keeps one gym from being listed six ways. Stored on the row
    so the database enforces it rather than every caller remembering to.

    Apostrophes vanish while other punctuation becomes a space: replacing them
    made "Gold's" into "gold s", which then failed to match "Golds" — the very
    duplicate this is for.
    """
    lowered = (value or "").casefold()
    without_apostrophes = "".join(
        character for character in lowered if character not in GYM_APOSTROPHES
    )
    kept = "".join(character if character.isalnum() or character.isspace() else " "
                   for character in without_apostrophes)
    return " ".join(kept.split())


class Gym(models.Model):
    """A place people train, shared between the users who train there.

    Created by users rather than imported: the point is that two people can see
    they are at the same gym, which only needs the gyms those people actually
    go to.
    """

    name = models.CharField(max_length=150)
    city = models.CharField(max_length=100, blank=True)
    country = models.CharField(max_length=100, blank=True)
    #: Match keys, maintained in `save` and unique together, so a near-repeat
    #: is refused by the database and not merely discouraged in the UI.
    normalized_name = models.CharField(max_length=150, db_index=True, editable=False)
    normalized_city = models.CharField(max_length=100, db_index=True, editable=False)
    #: Who added it. Kept for provenance; the gym outlives them leaving.
    created_by = models.ForeignKey(
        RepbaseUser,
        on_delete=models.SET_NULL,
        related_name="created_gyms",
        null=True,
        blank=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("name", "city")
        constraints = [
            models.UniqueConstraint(
                fields=("normalized_name", "normalized_city"),
                name="unique_gym_per_city",
            )
        ]

    def save(self, *args, **kwargs):
        self.name = (self.name or "").strip()
        self.city = (self.city or "").strip()
        self.country = (self.country or "").strip()
        self.normalized_name = normalize_gym_text(self.name)
        self.normalized_city = normalize_gym_text(self.city)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.name}, {self.city}" if self.city else self.name

    @property
    def member_count(self):
        return self.members.count()


class UserDiscipline(models.Model):
    """One athlete type a person identifies with.

    A row each rather than a list on the profile: "who else here climbs" stays
    a question the database can answer on any backend, which a JSON list cannot
    on SQLite.
    """

    profile = models.ForeignKey(
        RepbaseUser,
        on_delete=models.CASCADE,
        related_name="disciplines",
    )
    discipline = models.CharField(
        max_length=20,
        choices=RepbaseUser.TrainingStyle.choices,
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("discipline",)
        constraints = [
            models.UniqueConstraint(
                fields=("profile", "discipline"),
                name="unique_discipline_per_profile",
            )
        ]

    def __str__(self):
        return f"{self.profile}: {self.get_discipline_display()}"


#: Nutrition is stored to two decimal places, like every other measurement in
#: Repbase, and travels as a decimal string so it does not round through a
#: binary float on the way to the app.
NUTRITION_FIELD = dict(max_digits=8, decimal_places=2, validators=[MinValueValidator(0)])


class NutritionGoal(models.Model):
    """What someone is aiming for in a day. One row per person."""

    owner = models.OneToOneField(
        RepbaseUser,
        on_delete=models.CASCADE,
        related_name="nutrition_goal",
    )
    calories = models.DecimalField(default=Decimal("2000"), **NUTRITION_FIELD)
    protein_grams = models.DecimalField(default=Decimal("150"), **NUTRITION_FIELD)
    carbohydrate_grams = models.DecimalField(default=Decimal("200"), **NUTRITION_FIELD)
    fat_grams = models.DecimalField(default=Decimal("70"), **NUTRITION_FIELD)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.owner}: {self.calories} kcal"


class FoodMeal(models.Model):
    """One meal on one day.

    Meals are numbered rather than named breakfast/lunch/dinner, because people
    do not all eat on that schedule. `position` is what orders them; it is
    deliberately not unique per day, since deleting the second of four meals
    would otherwise have to renumber the rest inside the same transaction or
    fail.
    """

    owner = models.ForeignKey(
        RepbaseUser,
        on_delete=models.CASCADE,
        related_name="food_meals",
    )
    date = models.DateField(db_index=True)
    name = models.CharField(max_length=100)
    position = models.PositiveSmallIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("date", "position", "id")
        indexes = [models.Index(fields=("owner", "date"))]

    def __str__(self):
        return f"{self.date}: {self.name}"


class FoodNutritionSnapshot(models.Model):
    """Optional source/reference metadata; historical unknowns stay unknown."""

    source_id = models.CharField(max_length=40, blank=True, default="")
    serving_description = models.CharField(max_length=160, blank=True, default="")
    reference_quantity = models.DecimalField(
        max_digits=12, decimal_places=4, null=True, blank=True,
        validators=[MinValueValidator(Decimal("0.0001")), MaxValueValidator(Decimal("100000"))],
    )
    reference_unit = models.CharField(max_length=2, blank=True, default="")
    nutrients = models.JSONField(default=dict, blank=True)

    class Meta:
        abstract = True


class FoodEntry(FoodNutritionSnapshot):
    """One food inside a meal.

    Nutrition is held per serving with a separate serving count, so editing
    "two portions" to "three" does not require rescaling four numbers by hand
    and rounding each of them.
    """

    meal = models.ForeignKey(
        FoodMeal,
        on_delete=models.CASCADE,
        related_name="entries",
    )
    name = models.CharField(max_length=150)
    servings = models.DecimalField(
        max_digits=10,
        decimal_places=6,
        default=Decimal("1"),
        validators=[MinValueValidator(Decimal("0.000001")), MaxValueValidator(Decimal("9999.99"))],
    )
    calories = models.DecimalField(default=Decimal("0"), **NUTRITION_FIELD)
    protein_grams = models.DecimalField(default=Decimal("0"), **NUTRITION_FIELD)
    carbohydrate_grams = models.DecimalField(default=Decimal("0"), **NUTRITION_FIELD)
    fat_grams = models.DecimalField(default=Decimal("0"), **NUTRITION_FIELD)
    position = models.PositiveSmallIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("position", "id")

    def __str__(self):
        return f"{self.name} x{self.servings}"


class Cookbook(models.Model):
    """A private, owner-scoped collection. Publishing freezes a separate snapshot."""

    owner = models.ForeignKey(RepbaseUser, on_delete=models.CASCADE, related_name="cookbooks")
    name = models.CharField(max_length=80)
    source_post = models.ForeignKey("Post", on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name="cookbook_copies")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("name", "id")
        constraints = [models.UniqueConstraint(fields=("owner", "name"), name="unique_cookbook_name_per_owner")]


class SavedFoodMeal(models.Model):
    """A meal kept to reuse, with its ingredients.

    Separate from `FoodMeal`: a saved meal belongs to no day and is a template
    the user applies, so deleting the Tuesday it came from must not take it.
    """

    owner = models.ForeignKey(
        RepbaseUser,
        on_delete=models.CASCADE,
        related_name="saved_food_meals",
    )
    cookbook = models.ForeignKey(Cookbook, on_delete=models.RESTRICT, related_name="recipes")
    name = models.CharField(max_length=150)
    #: How it was made, when it was saved from a post that said.
    #:
    #: Copied at the moment of saving, like the foods beside it, so a library
    #: is a set of recipes somebody keeps rather than a set of pointers at
    #: posts that can be edited or deleted out from under them. Blank for a
    #: meal saved from a post whose author wrote none, which is most of them,
    #: and blank for one built from scratch.
    cooking_instructions = models.TextField(blank=True)
    #: The post this was copied from, when it was not made from scratch.
    #:
    #: Saving is idempotent on this: tapping Save on the same post twice
    #: hands back the copy already made rather than a second one. Without it
    #: the only thing to match on was the name, which the copy has already
    #: had a number appended to -- so every tap looked like a new meal and
    #: three taps filled the folder with "Meal 1", "Meal 1 2", "Meal 1 3".
    #:
    #: SET_NULL rather than CASCADE. The copy is the reader's own once made;
    #: the author deleting their post is not the reader losing their meal. It
    #: only stops being deduplicated, which cannot matter -- the post it
    #: would have been deduplicated against is gone.
    source_post = models.ForeignKey(
        "Post",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="%(class)s_copies",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("name", "id")
        constraints = [
            models.UniqueConstraint(
                fields=("cookbook", "name"),
                name="unique_saved_meal_name_per_cookbook",
            )
        ]

    def __str__(self):
        return self.name


class SavedFoodIngredient(FoodNutritionSnapshot):
    """One food inside a saved meal. Mirrors FoodEntry so applying one is a
    straight copy rather than a translation."""

    saved_meal = models.ForeignKey(
        SavedFoodMeal,
        on_delete=models.CASCADE,
        related_name="ingredients",
    )
    name = models.CharField(max_length=150)
    servings = models.DecimalField(
        max_digits=10,
        decimal_places=6,
        default=Decimal("1"),
        validators=[MinValueValidator(Decimal("0.000001")), MaxValueValidator(Decimal("9999.99"))],
    )
    calories = models.DecimalField(default=Decimal("0"), **NUTRITION_FIELD)
    protein_grams = models.DecimalField(default=Decimal("0"), **NUTRITION_FIELD)
    carbohydrate_grams = models.DecimalField(default=Decimal("0"), **NUTRITION_FIELD)
    fat_grams = models.DecimalField(default=Decimal("0"), **NUTRITION_FIELD)
    position = models.PositiveSmallIntegerField(default=1)

    class Meta:
        ordering = ("position", "id")

    def __str__(self):
        return f"{self.name} x{self.servings}"


class Follow(models.Model):
    """One person choosing to see another's posts.

    One-directional and immediate: following is not an agreement between two
    people, so there is no pending state and no matching row the other way. The
    pair is unique and nobody may follow themself, both in the database rather
    than in the view, because a duplicate row would show every one of that
    author's posts twice in the feed that joins through here.
    """

    follower = models.ForeignKey(
        RepbaseUser,
        on_delete=models.CASCADE,
        related_name="following",
    )
    following = models.ForeignKey(
        RepbaseUser,
        on_delete=models.CASCADE,
        related_name="followers",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-created_at", "-id")
        indexes = [
            models.Index(fields=("following", "-created_at")),
            models.Index(fields=("follower", "-created_at")),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=("follower", "following"),
                name="unique_follow_per_pair",
            ),
            # `condition` rather than `check`: Django renamed the keyword in 5.1
            # and dropped the old spelling in 6.0, and this project is past that.
            models.CheckConstraint(
                condition=~models.Q(follower=models.F("following")),
                name="follow_is_not_self",
            ),
        ]

    def __str__(self):
        return f"{self.follower} follows {self.following}"


class Notification(models.Model):
    """Something one person did that another should hear about.

    The in-app inbox is authoritative. When APNs is enabled, creation also
    writes a transactional delivery outbox; delivery failures never remove
    inbox activity and provider calls never run inside the web request.

    `actor` is who did it and `recipient` is who cares. Both are kept even
    when the object is gone: a comment deleted afterwards takes its
    notification with it, but a follow has nothing to point at and stands on
    the two people alone.
    """

    class Kind(models.TextChoices):
        FOLLOW = "follow", "Started following you"
        FOLLOW_REQUEST = "follow_request", "Asked to follow you"
        #: The other direction from the rest of these: the person told is the
        #: one who asked, and the actor is whoever let them in.
        FOLLOW_APPROVED = "follow_approved", "Accepted your follow request"
        LIKE = "like", "Liked your post"
        REPOST = "repost", "Reposted your post"
        COMMENT = "comment", "Commented on your post"
        MODERATION_REJECTED = "moderation_rejected", "Your post was not published"

    recipient = models.ForeignKey(
        RepbaseUser,
        on_delete=models.CASCADE,
        related_name="notifications",
    )
    actor = models.ForeignKey(
        RepbaseUser,
        on_delete=models.CASCADE,
        related_name="notifications_caused",
    )
    kind = models.CharField(max_length=20, choices=Kind.choices)
    #: What it was about, for the kinds that are about something.
    post = models.ForeignKey(
        "Post",
        on_delete=models.CASCADE,
        related_name="notifications",
        null=True,
        blank=True,
    )
    #: Carried so the row can quote what was said rather than only that
    #: something was. Deleting the comment deletes the notification with it,
    #: which is right: there is nothing left to read.
    comment = models.ForeignKey(
        "PostComment",
        on_delete=models.CASCADE,
        related_name="notifications",
        null=True,
        blank=True,
    )
    read_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-created_at", "-id")
        indexes = [
            models.Index(fields=("recipient", "-created_at")),
        ]

    def __str__(self):
        return f"{self.actor} {self.kind} -> {self.recipient}"


@transaction.atomic
def notify(recipient, actor, kind, post=None, comment=None):
    """Records a notification, and returns it, or None if there is none to make.

    Nobody is told about their own doing: liking your own post, commenting
    under yourself, reposting your own workout. The check lives here rather
    than at each of the five call sites, because it is the same check every
    time and one of them would eventually be written without it.

    Everything except a comment is deduplicated on the pair and the object, so
    unliking and liking again does not stack up a second row saying the same
    thing. A comment is not: each one is its own thing that was said.
    """
    if recipient_id_of(recipient) == recipient_id_of(actor):
        return None

    if kind == Notification.Kind.COMMENT:
        row = Notification.objects.create(
            recipient=recipient, actor=actor, kind=kind, post=post, comment=comment
        )
        created = True
    else:
        row, created = Notification.objects.get_or_create(
            recipient=recipient, actor=actor, kind=kind, post=post
        )
    if created:
        from .push import enqueue_notification
        enqueue_notification(row)
    return row


class PushDevice(models.Model):
    recipient = models.ForeignKey(RepbaseUser, on_delete=models.CASCADE)
    # Revoking the login token also removes its registrations and queued pushes.
    auth_token = models.ForeignKey("authtoken.Token", on_delete=models.CASCADE)
    token = models.CharField(max_length=512)
    environment = models.CharField(max_length=10, choices=[("sandbox", "Sandbox"), ("production", "Production")])
    community_enabled = models.BooleanField(default=False)
    generation = models.UUIDField(default=uuid.uuid4)
    registered_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["token", "environment"], name="unique_apns_device")]


class PushDelivery(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    notification = models.ForeignKey(Notification, on_delete=models.CASCADE)
    device = models.ForeignKey(PushDevice, on_delete=models.CASCADE)
    device_generation = models.UUIDField()
    status = models.CharField(max_length=10, default="queued")
    attempts = models.PositiveSmallIntegerField(default=0)
    next_attempt = models.DateTimeField(default=timezone.now)
    lease = models.UUIDField(null=True)
    last_error = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["notification", "device"], name="unique_notification_device_push")]
        indexes = [models.Index(fields=["status", "next_attempt"], name="push_dispatch_due")]


def recipient_id_of(profile):
    """The primary key, whether given a profile or already an id."""
    return getattr(profile, "pk", profile)


class FollowRequest(models.Model):
    """Somebody asking to follow a profile that is closed.

    Kept as its own table rather than as a pending state on `Follow`. Every
    query that decides what a person is allowed to see joins through Follow,
    so a pending row sitting in that table would be one forgotten filter away
    from handing a stranger the thing they were asking permission for. A
    request that is granted becomes a Follow and stops being a request.

    Unique per pair, and nobody may ask to follow themself -- both in the
    database, for the same reason Follow does it there.
    """

    requester = models.ForeignKey(
        RepbaseUser,
        on_delete=models.CASCADE,
        related_name="follow_requests_sent",
    )
    target = models.ForeignKey(
        RepbaseUser,
        on_delete=models.CASCADE,
        related_name="follow_requests_received",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-created_at", "-id")
        constraints = [
            models.UniqueConstraint(
                fields=("requester", "target"),
                name="unique_follow_request",
            ),
            models.CheckConstraint(
                condition=~models.Q(requester=models.F("target")),
                name="no_self_follow_request",
            ),
        ]

    def __str__(self):
        return f"{self.requester} -> {self.target} (pending)"


class Block(models.Model):
    """One person refusing to appear to another.

    Its own row rather than a flag on `Follow`, because a block has to work
    when neither person ever followed the other, and has to outlive the follows
    it removes: making one drops any follow in either direction, and this row is
    what stops them being remade. Like a follow it is unique per pair and cannot
    point at its own maker.

    No `updated_at`, because there is nothing to change — a block is made or
    lifted.
    """

    blocker = models.ForeignKey(
        RepbaseUser,
        on_delete=models.CASCADE,
        related_name="blocks",
    )
    blocked = models.ForeignKey(
        RepbaseUser,
        on_delete=models.CASCADE,
        related_name="blocked_by",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-created_at", "-id")
        # The unique constraint already indexes the pair blocker-first. This is
        # the other direction, which the feed asks on every page: has the author
        # of this row blocked the person reading it.
        indexes = [
            models.Index(fields=("blocked", "blocker")),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=("blocker", "blocked"),
                name="unique_block_per_pair",
            ),
            models.CheckConstraint(
                condition=~models.Q(blocker=models.F("blocked")),
                name="block_is_not_self",
            ),
        ]

    def __str__(self):
        return f"{self.blocker} blocks {self.blocked}"


# Every column added to a table the running server already writes carries a
# default in the database as well as in Python.
#
# `deploy.sh` migrates first and restarts last, and stops without restarting
# if a check in between fails. Until the restart, the code serving requests
# is the previous release, which does not know these columns exist and
# leaves them out of its INSERTs. A NOT NULL column with only a Python
# default would refuse every one of those: nobody could post until the
# restart, and not at all if the deploy stopped short.
EMPTY_JSON_LIST = models.Value([], output_field=models.JSONField())
STORED_TOTAL = dict(max_digits=10, decimal_places=2, db_default=Decimal("0"))


def post_photo_path(instance, filename):
    """Where a photo attached to a post lives.

    Named from the post id and a random suffix rather than the uploaded
    filename, which is chosen by the client and would otherwise let one
    author overwrite another's file.
    """
    suffix = pathlib.Path(filename).suffix.lower() or ".jpg"
    return f"post-photos/{instance.pk or 'new'}-{uuid.uuid4().hex}{suffix}"


def post_feed_photo_path(instance, filename):
    """Where the feed-sized copy of a post's photo lives.

    Its own directory rather than a suffix in the same one, so the originals
    can be moved to object storage, backed up or audited as a set without
    picking the derived copies out of them by filename.
    """
    suffix = pathlib.Path(filename).suffix.lower() or ".jpg"
    return f"post-photos/feed/{instance.pk or 'new'}-{uuid.uuid4().hex}{suffix}"


class Post(models.Model):
    """Something a user has chosen to show other people.

    A post carries its own copy of what was posted rather than rendering the
    live object. Editing last week's workout must not rewrite what people have
    already read, and deleting it must not empty a post that has been up for a
    month, so the links back to the source go null and the copy stays.

    `kind` says which of the three snapshot siblings exists. It is stored rather
    than inferred from which sibling is present, so a page of the feed can be
    ordered, counted and filtered without touching three more tables.
    """

    class Kind(models.TextChoices):
        WORKOUT = "workout", "Workout"
        MEAL = "meal", "Meal"
        COOKBOOK = "cookbook", "Cookbook"
        PLANNER = "planner", "Planner"
        #: Someone else's post, passed on. The only kind with no snapshot
        #: sibling of its own: what it shows is the post it points at, read
        #: live, because a repost that froze a copy would keep showing a
        #: caption its author had since corrected.
        REPOST = "repost", "Repost"
        #: A photo or a clip, and a caption, made from nothing recorded. No
        #: snapshot, so it claims nothing about what was done: the picture is
        #: the post. One with nothing yet to show -- its clip still uploading,
        #: processing or waiting for review -- is its author's alone; see
        #: `views.visible_posts_for`.
        MEDIA = "media", "Photo or video"

    class Visibility(models.TextChoices):
        PUBLIC = "public", "Public"
        FOLLOWERS = "followers", "Followers"
        PRIVATE = "private", "Private"

    author = models.ForeignKey(
        RepbaseUser,
        on_delete=models.CASCADE,
        related_name="posts",
    )
    kind = models.CharField(max_length=20, choices=Kind.choices)
    caption = models.CharField(max_length=300, blank=True)
    #: A photo the author chose to attach, if any.
    #:
    #: Deliberately separate from the snapshot beside it. The snapshot is
    #: what the server measured and no client may write; this is what the
    #: author wanted shown, and carries no claim about what was done.
    image = models.ImageField(
        upload_to=post_photo_path,
        blank=True,
        null=True,
        # Indexed because serving a photo asks whether its post has been taken
        # down, and that question is asked once per image request.
        db_index=True,
    )
    #: A smaller copy of `image`, for drawing a card.
    #:
    #: Derived, never uploaded: the client sends one photo and the server
    #: makes this from it. Empty is a normal state and not an error -- a photo
    #: already smaller than the box has nothing to gain from a second copy,
    #: and an unreadable one skips this rather than failing the post. Readers
    #: fall back to `image`, so the feed works either way and this is only
    #: ever an optimisation.
    feed_image = models.ImageField(
        upload_to=post_feed_photo_path,
        blank=True,
        null=True,
        db_index=True,
    )
    visibility = models.CharField(
        max_length=20,
        choices=Visibility.choices,
        default=Visibility.PUBLIC,
    )
    #: Taken down by a moderator.
    #:
    #: A flag rather than a delete: a report that turns out to be wrong should
    #: be reversible, and a post removed for cause is evidence if the same
    #: account is reported again. Hidden posts leave every feed, including
    #: their own author's — explaining the removal to them is a conversation
    #: this app does not have yet, and showing it only to them would read as
    #: though nothing had happened.
    is_hidden = models.BooleanField(default=False)
    hidden_at = models.DateTimeField(null=True, blank=True)
    #: Whether the author chose to show the weights they lifted.
    #:
    #: Recorded, but not consulted when rendering: a post that withholds them
    #: never had them written. The flag is here so the card can say the
    #: numbers were held back rather than absent, which is a different thing
    #: from a bodyweight session.
    shows_weights = models.BooleanField(default=True)
    #: The post being passed on, when this is a repost.
    #:
    #: Cascades, unlike the source links below. Those point at the thing a
    #: snapshot was taken from, and the snapshot outlives it; a repost holds no
    #: copy at all, so an original that is gone leaves nothing to show.
    repost_of = models.ForeignKey(
        "self",
        on_delete=models.CASCADE,
        related_name="reposts",
        null=True,
        blank=True,
    )
    # What the post was made from. Kept so the author's own workout, meal or
    # planner row can show that it has been posted, and shown to nobody else:
    # where a stranger's post came from is not a stranger's business. Null once
    # the source is deleted, which is the whole point of copying it first.
    source_session = models.ForeignKey(
        WorkoutSession,
        on_delete=models.SET_NULL,
        related_name="posts",
        null=True,
        blank=True,
    )
    source_meal = models.ForeignKey(
        FoodMeal,
        on_delete=models.SET_NULL,
        related_name="posts",
        null=True,
        blank=True,
    )
    source_planner_entry = models.ForeignKey(
        PlannerEntry,
        on_delete=models.SET_NULL,
        related_name="posts",
        null=True,
        blank=True,
    )
    #: Whether this was posted as a response to somebody else's post -- a
    #: "Your take". Not a kind: a take is a media, workout or meal post like
    #: any other, with its own caption, clip and snapshot, so a client built
    #: before takes existed draws it as the ordinary post it also is.
    #:
    #: Stored rather than read off `source_post`, which goes null when the
    #: post answered is deleted. A take whose source is gone is still a take,
    #: and its card says the original is no longer available rather than
    #: passing itself off as something made from nothing.
    is_take = models.BooleanField(default=False, db_default=False)
    #: The post this take answers, one step back.
    #:
    #: The direct source is what a card credits, and it is stored so drawing
    #: the card never walks a chain: a take of a take of a take reads one row
    #: for its credit, not three. SET_NULL because the take is its author's
    #: own work and outlives the thing it answered.
    #:
    #: Neither lineage column carries a single-column index. The partial
    #: indexes in Meta cover the same lookups -- and the delete of a source,
    #: which has to find its takes -- without a row for every post that is
    #: not a take, which is nearly all of them.
    source_post = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        related_name="takes",
        null=True,
        blank=True,
        db_index=False,
    )
    #: Where the chain started: the first post anybody took. The same as
    #: `source_post` for a take of an original. Kept so a whole family of
    #: takes can be recognised -- and stopped from filling a page -- without
    #: following links.
    original_post = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        related_name="take_family",
        null=True,
        blank=True,
        db_index=False,
    )
    #: Which version of the structured workout or recipe this post carries.
    #: A snapshot is frozen at publication and so far never rewritten, so
    #: this is 1 everywhere; it exists so that a take, or a saved copy, can
    #: say which version it was made from once an author can revise one.
    attachment_version = models.PositiveSmallIntegerField(default=1, db_default=1)
    #: The source's `attachment_version` when this take was made. Null for a
    #: post that is not a take, and for a take of a post with no workout or
    #: recipe to have a version of.
    source_attachment_version = models.PositiveSmallIntegerField(null=True, blank=True)
    #: The sound this post's clip is set to, when it uses one. A reference:
    #: the audio is stored once, under `Sound`, however many posts use it.
    sound = models.ForeignKey(
        "Sound",
        on_delete=models.SET_NULL,
        related_name="posts",
        null=True,
        blank=True,
        db_index=False,
    )
    #: The hashtags in the caption, normalised, in the order written, as
    #: `core.publication.hashtags_in` reads them. A list on the row so a card
    #: prints them without a query; `PostHashtag` holds the same tags as rows
    #: for the opposite question, which posts carry a tag. Both are written
    #: by `core.publication.write_hashtags` and by nothing else.
    hashtags = models.JSONField(default=list, blank=True, db_default=EMPTY_JSON_LIST)
    #: What the author says the post is about, as topic codes from the
    #: recommendation catalogue (`core.recommendations`), checked when given.
    #: Free text never lands here; that is what hashtags are for.
    topics = models.JSONField(default=list, blank=True, db_default=EMPTY_JSON_LIST)
    #: The language the caption is written in, as a BCP 47 tag ("en",
    #: "pt-BR"), when the client said. Blank is "not known", never a guess.
    language = models.CharField(max_length=16, blank=True, default="", db_default="")

    class Reuse(models.TextChoices):
        EVERYONE = "everyone", "Anyone who can see it"
        FOLLOWERS = "followers", "People who follow me"
        NOBODY = "nobody", "Nobody"

    #: Who may post a take of this. Its author always may. Saving a copy of
    #: the workout or recipe is not reuse and is not governed by this: a
    #: saved copy is private to whoever saved it.
    reuse_permission = models.CharField(
        max_length=20, choices=Reuse.choices, default=Reuse.EVERYONE,
        db_default=Reuse.EVERYONE.value,
    )
    #: An optional prompt the post answers -- "Gym lore", "Rack taken" -- as
    #: a code from `core.publication.PROMPTS`. A way into posting and a way
    #: to browse, not another feed.
    prompt = models.CharField(max_length=24, blank=True, default="", db_default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    # Existing creation paths stay compatible until asynchronous upload wiring
    # is enabled. Pending transitions explicitly clear published_at.
    moderation_status = models.CharField(max_length=16, default='approved', choices=[
        ('pending', 'Pending'), ('flagged', 'Flagged'), ('approved', 'Approved'),
        ('rejected', 'Rejected')])
    published_at = models.DateTimeField(default=timezone.now, null=True, db_index=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    moderation_generation = models.UUIDField(default=uuid.uuid4)
    moderation_child_hold = models.BooleanField(default=False)

    class Meta:
        ordering = ("-published_at", "-id")
        # Named in the order the feed reads them: narrowed to the people being
        # followed, then walked backwards from a (published_at, id) cursor. The
        # second index is the same walk without the author filter, which is what
        # a single profile's posts and any unfiltered page do.
        indexes = [
            models.Index(fields=("author", "-published_at", "-id")),
            models.Index(fields=("-published_at", "-id")),
            # The takes of one post, and the posts using one sound, each
            # newest first: an equality on the reference and then the same
            # (published_at, id) walk as the feed, which is the order a
            # multicolumn B-tree serves from one end. Partial, because all
            # but a few posts have neither and a NULL entry for each of them
            # would be most of the index.
            models.Index(
                fields=("source_post", "-published_at", "-id"),
                name="post_takes_newest",
                condition=models.Q(source_post__isnull=False),
            ),
            models.Index(
                fields=("sound", "-published_at", "-id"),
                name="post_sound_uses_newest",
                condition=models.Q(sound__isnull=False),
            ),
            # Read only by the delete of an original, to null this column on
            # its family. Without it that delete scans every post.
            models.Index(
                fields=("original_post",),
                name="post_take_family",
                condition=models.Q(original_post__isnull=False),
            ),
            # The posts answering one prompt, newest first. Partial for the
            # reason the three above are: most posts answer none.
            models.Index(
                fields=("prompt", "-published_at", "-id"),
                name="post_prompt_newest",
                condition=~models.Q(prompt=""),
            ),
        ]

    def __str__(self):
        return f"{self.author}: {self.get_kind_display()}"

    @property
    def is_open_to_everyone(self):
        """Whether anybody signed in may read this, the author's profile
        included in the question. What a take may be made of: a post some
        people cannot see must not be answered in front of them."""
        return self.visibility == self.Visibility.PUBLIC and self.author.is_profile_public


class Sound(models.Model):
    """Audio a post's clip can be set to, owned by whoever made it.

    One row and one stored file per sound, referenced by every post that uses
    it, so a sound used a thousand times is stored once and taking it down is
    one change. Nothing here copies audio.

    A sound is removed by status, not deleted: the posts using it keep their
    reference, stop showing its credit, and get it back if the removal is
    reversed. Deleting the owner's account deletes it, and the posts that
    used it simply have no sound.
    """

    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        REMOVED = "removed", "Removed"

    owner = models.ForeignKey(
        RepbaseUser, on_delete=models.CASCADE, related_name="sounds"
    )
    #: The post whose clip this audio came from. Null once that post is
    #: deleted; the sound is its owner's and carries on.
    origin_post = models.OneToOneField(
        Post,
        on_delete=models.SET_NULL,
        related_name="original_sound",
        null=True,
        blank=True,
    )
    title = models.CharField(max_length=120)
    duration_ms = models.PositiveIntegerField(null=True, blank=True)
    #: Where the prepared audio is in media storage. Blank until it has been
    #: extracted, which happens outside any request.
    audio_key = models.CharField(max_length=255, blank=True, default="")
    reuse_permission = models.CharField(
        max_length=20, choices=Post.Reuse.choices, default=Post.Reuse.EVERYONE
    )
    status = models.CharField(
        max_length=10, choices=Status.choices, default=Status.ACTIVE
    )
    removed_at = models.DateTimeField(null=True, blank=True)
    #: Who took it down: its owner, or a moderator. Its owner can put back
    #: what they took down themselves, and nobody but a moderator can put
    #: back what a moderator did.
    removed_by_moderator = models.BooleanField(default=False)
    #: How many times preparing the audio has been tried, so a clip that
    #: cannot be read is given up on rather than tried for ever.
    prepare_attempts = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            # What the worker asks for: sounds still waiting for their audio.
            models.Index(
                fields=("created_at",), name="sound_awaiting_audio",
                condition=models.Q(audio_key="", status="active"),
            ),
        ]

    def __str__(self):
        return f"{self.title} ({self.owner})"

    @property
    def is_prepared(self):
        return bool(self.audio_key)


class PostHashtag(models.Model):
    """One hashtag on one post.

    The tag is the normalised text itself rather than a reference to a row
    of tags: there is nothing else to say about a tag, and a second table
    would add a lookup and a race to every publication to save a few bytes.

    Unique on (tag, post) in that order, which is also the index the one
    question asked of this table needs: the posts carrying a tag, newest
    first -- an equality on the tag, then post ids walked from the top.
    """

    post = models.ForeignKey(Post, on_delete=models.CASCADE, related_name="hashtag_rows")
    tag = models.CharField(max_length=50)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("tag", "post"), name="one_row_per_tag_and_post")
        ]

    def __str__(self):
        return f"#{self.tag} on post {self.post_id}"


class MediaScreeningJob(models.Model):
    """Bounded durable work, one current revision per post; no raw provider data."""
    post = models.OneToOneField(Post, on_delete=models.CASCADE, related_name='screening_job')
    generation = models.UUIDField()
    consent_version = models.CharField(max_length=100)
    threshold = models.FloatField()
    state = models.CharField(max_length=16, default='queued')
    attempts = models.PositiveSmallIntegerField(default=0)
    lease = models.UUIDField(null=True)
    lease_until = models.DateTimeField(null=True)
    next_attempt_at = models.DateTimeField(default=timezone.now, db_index=True)
    error_code = models.CharField(max_length=40, blank=True)
    evidence = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=['state', 'next_attempt_at'])]


class PendingMediaDeletion(models.Model):
    """Durable storage cleanup, independent of the deleted account's lifetime."""

    name = models.CharField(max_length=500, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)


class PostWorkout(models.Model):
    """What a posted workout looked like the moment it was posted.

    Every figure here was computed once, at post time, from the session's sets
    and route, then frozen. A page of fifty posts cannot walk fifty lists of
    route points to report fifty distances, and the points themselves are never
    copied: the first and last fix of a run from home is a home address.

    The `related_name` is the key the post goes out under: the response carries
    `workout`, `meal` and `planner` side by side with exactly one of them
    non-null, and nothing has to translate between the column and the wire.

    What is nullable here is what can genuinely be absent — a session with no
    template has no type, one that was never started has no duration, a lifting
    session has no distance. Everything a card must print is not.
    """

    post = models.OneToOneField(
        Post,
        on_delete=models.CASCADE,
        related_name="workout",
    )
    #: Resolved at post time and never looked up again: the session's template
    #: link is nullable and a template can be renamed, so reading it live would
    #: show a name the post never went out with, or none at all.
    title = models.CharField(max_length=150)
    # Nullable rather than blank: an ad-hoc session has no template to take a
    # type from, and a null generates a plain optional in clients instead of a
    # choice-or-empty-string union. Clients draw the lifting card when it is
    # absent.
    workout_type = models.CharField(
        max_length=20,
        choices=WorkoutTemplate.WorkoutType.choices,
        null=True,
        blank=True,
        default=None,
    )
    #: The workout's activity at post time (`core.activities`), copied
    #: wherever `workout_type` is. Null for the same reason that is: an ad-hoc
    #: session has no workout to take one from. Posts from before activities
    #: existed were backfilled from their `workout_type`, which was all the
    #: activity anybody could have meant then.
    activity = models.CharField(max_length=40, null=True, blank=True, default=None)
    #: When the training happened, taken from the session's end, start or
    #: creation in that order. The post's own `created_at` is when it was
    #: shared, which is a different date whenever someone posts yesterday.
    performed_at = models.DateTimeField()
    duration_seconds = models.PositiveIntegerField(null=True, blank=True)
    #: The cardio finisher, copied whole or not at all: a machine with no time,
    #: or a time with no machine, gives a card nothing to draw.
    cardio_machine = models.CharField(
        max_length=20,
        choices=CardioMachine.choices,
        null=True,
        blank=True,
        default=None,
    )
    cardio_seconds = models.PositiveIntegerField(null=True, blank=True)
    cardio_distance_km = models.DecimalField(
        max_digits=7,
        decimal_places=3,
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
    )
    #: Kilometers and meters, like every other measurement in Repbase. Nothing
    #: about the author is copied into a snapshot, their unit preference least
    #: of all, or the card would keep the poster's units on every reader's
    #: screen forever.
    route_distance_km = models.DecimalField(
        max_digits=7,
        decimal_places=3,
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
    )
    #: Whole seconds. The live session reports this as a float, and a fraction
    #: of a second of pace is not something anyone reads off a card.
    pace_seconds_per_km = models.PositiveIntegerField(null=True, blank=True)
    elevation_gain_m = models.DecimalField(
        max_digits=7,
        decimal_places=1,
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
    )
    # The three figures a card prints, added up once from the exercise rows
    # when the snapshot is written (`summarise`), so a page of cards can be
    # drawn without loading any of those rows. The rows cannot change after
    # publication, so neither can these. A reader who opens the post gets the
    # rows and figures summed from them, as before.
    #
    # A null `exercise_count` means "not added up", and a reader of the
    # summary then gets the figures from the rows after all. That is the
    # state of a snapshot written by the previous release between a
    # migration and the restart that follows it: that code writes the rows
    # and has never heard of these columns. Zero would be a wrong answer
    # that looked like a right one.
    exercise_count = models.PositiveSmallIntegerField(null=True, blank=True)
    total_set_count = models.PositiveIntegerField(null=True, blank=True)
    #: Null, not zero, when no exercise logged a load.
    total_volume_kg = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True
    )

    def __str__(self):
        return self.title

    def summarise(self, exercises):
        """Set the stored figures from this workout's exercise rows."""
        volumes = [row.volume_kg for row in exercises if row.volume_kg is not None]
        self.exercise_count = len(exercises)
        self.total_set_count = sum(row.set_count for row in exercises)
        self.total_volume_kg = sum(volumes) if volumes else None


class PostWorkoutExercise(models.Model):
    """One exercise as it stood in a posted workout.

    Per exercise rather than per set, because "Bench Press 4 x 8 at 80 kg" is
    the line a reader wants and set-by-set detail is training-log material for
    the person who did it; at fifty posts a page, per-set rows would put around
    fifteen hundred objects on the wire to render nothing. Per exercise rather
    than one summary line on the post, because a post has a detail view and the
    session it came from may be long deleted by the time anyone opens it.

    Weight, reps, volume and distance are null when no set carried them: a
    bodyweight session and an unlogged one must not both read "0 kg". The
    totals for the whole workout are summed from these rows when the post is
    rendered rather than stored, so a figure under a card cannot disagree with
    the rows printed inside it.
    """

    post_workout = models.ForeignKey(
        PostWorkout,
        on_delete=models.CASCADE,
        related_name="exercises",
    )
    #: Copied, not linked. The exercise itself survives — the FK on a live
    #: session is PROTECT — but it can be renamed, and a snapshot records what
    #: the exercise was called on the day.
    name = models.CharField(max_length=150)
    order = models.PositiveIntegerField(default=1)
    #: Sets that recorded a weight, a rep count or a distance. Deliberately not
    #: "sets with a `completed_at`", which is how the records and progress
    #: queries count: whether the app writes that timestamp for every set a user
    #: ticks is not visible from the backend, and a set with numbers in it was
    #: plainly performed.
    set_count = models.PositiveIntegerField(default=0)
    #: The heaviest logged set, which is the pair a card line quotes.
    top_set_weight_kg = models.DecimalField(
        max_digits=7,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
    )
    top_set_reps = models.PositiveIntegerField(null=True, blank=True)
    total_reps = models.PositiveIntegerField(null=True, blank=True)
    #: Sum of weight times reps over the sets that logged both, in the same
    #: 12/2 shape the exercise progress endpoint already sends volume in, so one
    #: lift's volume has one shape across the API.
    volume_kg = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
    )
    distance_km = models.DecimalField(
        max_digits=7,
        decimal_places=3,
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
    )

    class Meta:
        ordering = ("order", "id")

    def __str__(self):
        return f"{self.name} x{self.set_count}"


class PostCookbook(models.Model):
    """One bounded publication snapshot, fetched in full only on detail."""

    post = models.OneToOneField(Post, on_delete=models.CASCADE, related_name="cookbook")
    name = models.CharField(max_length=80)
    recipe_count = models.PositiveSmallIntegerField()
    recipes = models.JSONField(default=list)

    class Meta:
        constraints = [models.CheckConstraint(condition=models.Q(recipe_count__gte=1, recipe_count__lte=20),
                                               name="published_cookbook_recipe_limit")]


class PostMeal(models.Model):
    """What a posted meal looked like the moment it was posted.

    Totals are not stored. They are summed from the rows below when the post is
    rendered, the same arithmetic `FoodMealSerializer` runs over a live meal, so
    the numbers under a card can never drift from the foods listed inside it.
    """

    post = models.OneToOneField(
        Post,
        on_delete=models.CASCADE,
        related_name="meal",
    )
    name = models.CharField(max_length=100)
    date = models.DateField()
    #: How the meal was made, written by the author when they posted it.
    #:
    #: On the snapshot rather than on the meal it was taken from, like
    #: everything else here. A recipe edited next week must not rewrite what
    #: people already read under a post from today, and the same meal logged
    #: again is a different day's cooking that may have gone differently.
    #:
    #: Blank is the normal case. Most meals are assembled rather than cooked,
    #: and a post that says nothing about method is not incomplete.
    cooking_instructions = models.TextField(blank=True)
    # What a card prints, added up once from the food rows when the snapshot
    # is written (`summarise`), for the reason PostWorkout's figures are, and
    # with the same meaning for a null `entry_count`: not added up.
    entry_count = models.PositiveSmallIntegerField(null=True, blank=True)
    total_calories = models.DecimalField(default=Decimal("0"), **STORED_TOTAL)
    total_protein_grams = models.DecimalField(default=Decimal("0"), **STORED_TOTAL)
    total_carbohydrate_grams = models.DecimalField(default=Decimal("0"), **STORED_TOTAL)
    total_fat_grams = models.DecimalField(default=Decimal("0"), **STORED_TOTAL)

    SUMMED = ("calories", "protein_grams", "carbohydrate_grams", "fat_grams")

    def __str__(self):
        return f"{self.date}: {self.name}"

    def summarise(self, entries):
        """Set the stored figures from this meal's food rows: per-serving
        figure times servings, the arithmetic the rendered totals use."""
        self.entry_count = len(entries)
        for field in self.SUMMED:
            total = sum(
                ((getattr(row, field) or Decimal("0")) * (row.servings or Decimal("0")) for row in entries),
                Decimal("0"),
            )
            setattr(self, f"total_{field}", total.quantize(Decimal("0.01")))


class PostMealEntry(FoodNutritionSnapshot):
    """One food inside a posted meal.

    Mirrors `FoodEntry` field for field, per-serving split included, so
    freezing a meal is a copy rather than a translation and both sides derive
    their totals by multiplying the same two numbers.
    """

    post_meal = models.ForeignKey(
        PostMeal,
        on_delete=models.CASCADE,
        related_name="entries",
    )
    name = models.CharField(max_length=150)
    servings = models.DecimalField(
        max_digits=10,
        decimal_places=6,
        default=Decimal("1"),
        validators=[MinValueValidator(Decimal("0.000001")), MaxValueValidator(Decimal("9999.99"))],
    )
    calories = models.DecimalField(default=Decimal("0"), **NUTRITION_FIELD)
    protein_grams = models.DecimalField(default=Decimal("0"), **NUTRITION_FIELD)
    carbohydrate_grams = models.DecimalField(default=Decimal("0"), **NUTRITION_FIELD)
    fat_grams = models.DecimalField(default=Decimal("0"), **NUTRITION_FIELD)
    position = models.PositiveSmallIntegerField(default=1)

    class Meta:
        ordering = ("position", "id")

    def __str__(self):
        return f"{self.name} x{self.servings}"


class PostPlannerEntry(models.Model):
    """What a posted planner item looked like the moment it was posted.

    `is_complete` is frozen as a boolean instead of copying `completed_at`: the
    minute a task was ticked is not feed material, and an event can never be
    completed at all, so the timestamp is structurally absent for half of them.

    Notes are not copied here, nor from a session's exercises. Those fields were
    written by people who had no social feature to consider, and carrying them
    into a post would disclose old text retroactively.
    """

    post = models.OneToOneField(
        Post,
        on_delete=models.CASCADE,
        related_name="planner",
    )
    kind = models.CharField(max_length=10, choices=PlannerEntry.Kind.choices)
    title = models.CharField(max_length=150)
    category = models.CharField(max_length=20, choices=PlannerCategory.choices)
    scheduled_date = models.DateField()
    #: Null means the day was enough, exactly as on the entry it was taken from.
    scheduled_time = models.TimeField(null=True, blank=True)
    is_complete = models.BooleanField(default=False)

    def __str__(self):
        return f"{self.scheduled_date}: {self.title}"


def post_video_path(instance, filename):
    """Where a post's clip lives. Server-chosen, like every stored name."""
    suffix = pathlib.Path(filename).suffix.lower() or ".mp4"
    return f"post-videos/{uuid.uuid4().hex}{suffix}"


class PostVideo(models.Model):
    """A short clip attached to a post.

    Its own row rather than three more columns on Post, for the reason the
    snapshots are siblings: most posts have none, and a clip carries a review
    state that a photo does not.

    The review state exists because the automated classifier reads text and
    still images, not video. A photo is checked before it is published; a clip
    cannot be, so where moderation is on it waits for a person -- shown to its
    author, marked as waiting, and to nobody else until a moderator approves
    it. Where moderation is off (development) it is approved on arrival.

    Everything numeric here was measured by `core.uploads.normalise_video`
    from the file itself, never taken from the request.
    """

    class Status(models.TextChoices):
        PENDING = "pending", "Waiting for review"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"

    post = models.OneToOneField(Post, on_delete=models.CASCADE, related_name="video")
    processing_state = models.CharField(max_length=16, default='ready')
    variants = models.JSONField(default=list)
    thumbnail_key = models.CharField(max_length=255, blank=True)
    processing_error = models.CharField(max_length=40, blank=True)
    #: Indexed because serving a clip asks whether it may still be served, and
    #: that question is asked by file name once per request.
    file = models.FileField(upload_to=post_video_path, max_length=255, db_index=True)
    #: "video/mp4" or "video/quicktime", as the bytes turned out to be.
    content_type = models.CharField(max_length=40)
    #: The picture's sample entry: avc1, avc3, hvc1 or hev1.
    codec = models.CharField(max_length=8)
    duration_ms = models.PositiveIntegerField()
    width = models.PositiveIntegerField()
    height = models.PositiveIntegerField()
    size_bytes = models.PositiveBigIntegerField()
    has_audio = models.BooleanField(default=False)
    status = models.CharField(
        max_length=10, choices=Status.choices, default=Status.PENDING, db_index=True
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(
        "auth.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reviewed_post_videos",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("created_at", "id")
        indexes = [models.Index(fields=("status", "created_at"))]

    def __str__(self):
        return f"video on post {self.post_id} ({self.status})"


#: What a day starts with when someone first opens it. Four is what the app has
#: always drawn, and it lives here now rather than there: the screens are meant
#: to show what the server holds, and a slot drawn only by the client is a row
#: the server does not have.
DEFAULT_FOOD_MEAL_COUNT = 4

#: A ceiling on how many meals one day can be made to hold. Without it, asking
#: to apply a saved meal at position 900 would quietly create 900 rows.
MAX_FOOD_MEALS_PER_DAY = 12


def food_meals_for_day(owner, date, at_least=0):
    """The meals on one day, creating any missing up to `at_least`.

    A day is not a row of its own; it is however many meals sit on that date.
    This is what gives a freshly opened day the empty slots to log into, and it
    is idempotent, so opening the same day twice does not double them.

    New meals are numbered up from the highest position already there rather
    than from the count, because positions are deliberately not unique per day
    and a deleted middle meal would otherwise make the next one collide with a
    position still in use.
    """
    def current():
        return list(
            FoodMeal.objects.filter(owner=owner, date=date)
            .prefetch_related("entries")
            .order_by("position", "id")
        )

    meals = current()
    wanted = min(max(at_least, 0), MAX_FOOD_MEALS_PER_DAY)
    if len(meals) >= wanted:
        return meals

    next_position = max((meal.position for meal in meals), default=0) + 1
    FoodMeal.objects.bulk_create([
        FoodMeal(
            owner=owner,
            date=date,
            name=f"Meal {next_position + offset}",
            position=next_position + offset,
        )
        for offset in range(wanted - len(meals))
    ])
    return current()


class DailyStepCount(models.Model):
    """One day's steps, as Apple Health reported them.

    Stored as a day and a total rather than as individual samples. Health
    records the same steps from a phone and a watch separately, so the device
    asks it for a de-duplicated sum and sends that one number here; keeping
    the samples would mean re-deriving that sum on every read and getting it
    wrong the first time someone wears both.

    Steps are not something Repbase can produce on its own, so a day with no
    row means Health was never asked, not that nobody walked.
    """

    owner = models.ForeignKey(
        RepbaseUser,
        on_delete=models.CASCADE,
        related_name="daily_step_counts",
    )
    day = models.DateField(db_index=True)
    steps = models.PositiveIntegerField(validators=[MinValueValidator(0)])
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("-day",)
        constraints = [
            models.UniqueConstraint(
                fields=("owner", "day"),
                name="unique_step_count_per_day",
            )
        ]

    def __str__(self):
        return f"{self.owner}: {self.steps} steps on {self.day}"


class Gear(models.Model):
    """A shoe or a bike, and the distance put through it.

    Kept as its own record rather than a label on a session so that mileage
    survives: a shoe outlives any one run, and the question it exists to
    answer is how much is left in it.
    """

    class Kind(models.TextChoices):
        SHOE = "shoe", "Shoe"
        BIKE = "bike", "Bike"

    #: Which workout type each kind of gear belongs to. A bike is not worn on a
    #: run, and attaching one to a swim is a mistake worth refusing rather than
    #: quietly recording.
    WORKOUT_TYPES = {
        Kind.SHOE: (WorkoutTemplate.WorkoutType.RUNNING,),
        Kind.BIKE: (WorkoutTemplate.WorkoutType.BIKING,),
    }

    owner = models.ForeignKey(
        RepbaseUser,
        on_delete=models.CASCADE,
        related_name="gear",
    )
    kind = models.CharField(max_length=8, choices=Kind.choices)
    name = models.CharField(max_length=80)
    brand = models.CharField(max_length=60, blank=True)
    notes = models.TextField(blank=True)
    #: Distance already on it before Repbase started counting, so a shoe added
    #: half way through its life reports its real age rather than starting over.
    initial_distance_km = models.DecimalField(
        max_digits=8,
        decimal_places=3,
        default=0,
        validators=[MinValueValidator(0)],
    )
    #: The distance at which the user wants to be told it is due for
    #: replacement. Optional and never guessed: how long a shoe lasts depends
    #: on the shoe, the runner and the ground, and inventing a number here
    #: would be advice dressed up as a measurement.
    retire_at_km = models.DecimalField(
        max_digits=8,
        decimal_places=3,
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
    )
    #: Preselected for new sessions of the matching type.
    is_default = models.BooleanField(default=False)
    #: Set when the user retires it. Retired gear keeps its mileage and stops
    #: being offered; nothing is deleted, because the history of what was worn
    #: is the point.
    retired_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("kind", "name")
        constraints = [
            models.UniqueConstraint(
                fields=("owner", "kind", "name"),
                name="unique_gear_name_per_kind",
            ),
            models.UniqueConstraint(
                fields=("owner", "kind"),
                condition=models.Q(is_default=True),
                name="one_default_gear_per_kind",
            ),
        ]

    @property
    def is_retired(self):
        return self.retired_at is not None

    def __str__(self):
        return f"{self.owner}: {self.name}"


class WorkoutCycle(models.Model):
    """A rotation that repeats every N days, whatever weekday that lands on.

    ``WorkoutRecurrence`` cannot express this. It stores a weekday, and an
    eight-day split has none: it falls on Monday, then Tuesday, then Wednesday,
    drifting forever. A cycle stores a length and an anchor instead, and the
    weekday is simply whatever the arithmetic produces.

    Anchoring to a date is also what makes "I rested today, push everything
    back" a single change. Every future date is derived from the anchor, so
    moving it moves the whole rotation; a weekly rule could only be shifted by
    becoming a rule about a different weekday.

    Like recurrences, a cycle covers the half-open range
    ``[effective_from, effective_until)``. Changing a plan closes the rule in
    force and opens a new one, so weeks that already happened keep resolving
    through whatever was planned then.
    """

    owner = models.ForeignKey(
        RepbaseUser,
        on_delete=models.CASCADE,
        related_name="workout_cycles",
    )
    name = models.CharField(max_length=80, blank=True)
    #: Days in one turn, rest days included. A six-workout two-rest rotation is
    #: eight, not six, or "which day am I on" has no answer.
    length = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(31)]
    )
    #: The date slot 1 falls on. Shifting the plan moves this and nothing else.
    anchor_date = models.DateField()
    effective_from = models.DateField(db_index=True)
    effective_until = models.DateField(null=True, blank=True, db_index=True)
    #: The last date already turned into schedule rows, so generating twice
    #: does not have to reconsider days it has already written.
    materialized_through = models.DateField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("-effective_from", "-id")

    @property
    def is_active(self):
        return self.effective_until is None

    def position(self, day):
        """Which slot of the rotation a date falls on, counting from one.

        Python's modulo is non-negative for a positive divisor, so a date
        before the anchor still lands on a real slot rather than a negative
        one.
        """
        return ((day - self.anchor_date).days % self.length) + 1

    def slot(self, day):
        """The slot for a date, or None where the rotation has no slot set."""
        return self.slots.filter(position=self.position(day)).first()

    def __str__(self):
        return f"{self.owner}: {self.name or 'cycle'} ({self.length} days)"


class WorkoutCycleSlot(models.Model):
    """One day of a rotation.

    A null workout is a rest day, and it is stored rather than implied: a gap
    and a deliberate rest look the same in a calendar, and only one of them is
    part of the plan.
    """

    cycle = models.ForeignKey(
        WorkoutCycle,
        on_delete=models.CASCADE,
        related_name="slots",
    )
    #: 1 through the cycle's length.
    position = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1)]
    )
    workout = models.ForeignKey(
        WorkoutTemplate,
        on_delete=models.CASCADE,
        related_name="cycle_slots",
        null=True,
        blank=True,
    )

    class Meta:
        ordering = ("position",)
        constraints = [
            models.UniqueConstraint(
                fields=("cycle", "position"),
                name="unique_slot_position_per_cycle",
            )
        ]

    @property
    def is_rest(self):
        return self.workout_id is None

    def __str__(self):
        return f"{self.cycle_id} #{self.position}"


class PostReport(models.Model):
    """Someone flagging a post for a human to look at.

    The reason is a fixed list rather than free text: a moderator triaging a
    queue needs to sort and count, which prose does not allow, and a reporter
    in the moment of wanting something gone should be choosing rather than
    composing. ``detail`` is there for the case the list does not cover, and
    is optional everywhere else.

    One row per person, post and reason. Retries are idempotent while distinct
    violations can reach the queue independently.

    Cascades with the post. A report about something that no longer exists is
    not something anyone can act on.
    """

    class Reason(models.TextChoices):
        SPAM = "spam", "Spam or misleading"
        HARASSMENT = "harassment", "Harassment or bullying"
        HATE = "hate", "Hate speech"
        VIOLENCE = "violence", "Violence or threats"
        NUDITY = "nudity", "Nudity or sexual content"
        #: This app is about training and food, which is the ground unsafe
        #: advice about both grows on. Worth its own reason rather than being
        #: folded into "something else", where it would never be counted.
        HARM = "harm", "Promotes self-harm or disordered eating"
        ADVICE = "advice", "Dangerous or false advice"
        OTHER = "other", "Something else"

    post = models.ForeignKey(
        Post,
        on_delete=models.CASCADE,
        related_name="reports",
    )
    reporter = models.ForeignKey(
        RepbaseUser,
        on_delete=models.CASCADE,
        related_name="post_reports",
    )
    reason = models.CharField(max_length=20, choices=Reason.choices)
    #: Only ever read by a moderator, so it is not returned to anybody else.
    detail = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    #: What a moderator decided, and when. Null means nobody has looked yet,
    #: which is what makes the queue a queue: without it, a handled report and
    #: a new one are the same row.
    class Resolution(models.TextChoices):
        NO_ACTION = "no_action", "Looked, no action needed"
        HIDDEN = "hidden", "Post hidden"
        DELETED = "deleted", "Post deleted"

    reviewed_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(
        "auth.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reviewed_post_reports",
    )
    resolution = models.CharField(
        max_length=20, choices=Resolution.choices, blank=True
    )

    class Meta:
        ordering = ("-created_at", "-id")
        constraints = [
            models.UniqueConstraint(
                fields=("post", "reporter", "reason"),
                name="one_post_report_per_person_reason",
            )
        ]
        indexes = [
            models.Index(fields=("post", "created_at")),
        ]

    def __str__(self):
        return f"{self.reason} on post {self.post_id}"


class PostLike(models.Model):
    """One person's like of one post.

    A row per like rather than a counter on the post. Unliking is then a
    delete, two taps in the same second cannot both increment, and the count is
    always exactly who is in this table -- a number that can drift away from
    the people it claims to represent is worse than no number.
    """

    post = models.ForeignKey(
        Post,
        on_delete=models.CASCADE,
        related_name="likes",
    )
    user = models.ForeignKey(
        RepbaseUser,
        on_delete=models.CASCADE,
        related_name="post_likes",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["post", "user"],
                name="unique_post_like",
            )
        ]
        indexes = [
            models.Index(fields=["post", "-created_at"]),
            # One person's recent likes, which is where the For You page
            # starts working out what they are into.
            models.Index(fields=["user", "-created_at"]),
        ]

    def __str__(self):
        return f"like on post {self.post_id}"


class PostTried(models.Model):
    """Somebody saying "I tried this" about a post.

    A statement the person chooses to make, by pressing a button. It is never
    written from anything they tracked: finishing a workout saved from a post,
    or logging a meal made from one, does not create a row here, and nothing
    that reads private training or nutrition records may. The ranking counts
    it as the reader's own word and nothing else stands in for it.

    A row per person and post, like a like, so it can be taken back and
    cannot be said twice.
    """

    post = models.ForeignKey(Post, on_delete=models.CASCADE, related_name="tried")
    user = models.ForeignKey(RepbaseUser, on_delete=models.CASCADE, related_name="posts_tried")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["post", "user"], name="unique_post_tried")
        ]
        indexes = [
            models.Index(fields=["user", "-created_at"]),
            models.Index(fields=["created_at"]),
        ]

    def __str__(self):
        return f"tried post {self.post_id}"


class SocialFlag(models.Model):
    """The stage one part of the new Social has been released to
    (`core.rollout`). No row means the default for the deployment."""

    name = models.CharField(max_length=40, unique=True)
    stage = models.CharField(max_length=10, default="off")
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.name}: {self.stage}"


class SocialCohortMember(models.Model):
    """An account invited to what is released to the `cohort` stage."""

    user = models.OneToOneField(RepbaseUser, on_delete=models.CASCADE, related_name="social_cohort")
    added_at = models.DateTimeField(auto_now_add=True)
    note = models.CharField(max_length=200, blank=True, default="")

    def __str__(self):
        return f"cohort member {self.user_id}"


class SocialRolloutEvent(models.Model):
    """One change of stage: what moved, who moved it, the revisions it was
    tested at, and what the release gates said at that moment. The record
    the plan asks for, written by the act and not from memory afterwards."""

    flag = models.CharField(max_length=40)
    from_stage = models.CharField(max_length=10)
    to_stage = models.CharField(max_length=10)
    changed_by = models.CharField(max_length=150, blank=True, default="")
    backend_revision = models.CharField(max_length=64, blank=True, default="")
    client_build = models.CharField(max_length=64, blank=True, default="")
    #: Widened although a gate was failing.
    forced = models.BooleanField(default=False)
    gates = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("-created_at", "-id")

    def __str__(self):
        return f"{self.flag}: {self.from_stage} -> {self.to_stage}"


class DirectMessage(models.Model):
    """One private copy, with the sender's retry key scoped to that account."""
    sender = models.ForeignKey(RepbaseUser, on_delete=models.CASCADE, related_name="sent_messages")
    recipient = models.ForeignKey(RepbaseUser, on_delete=models.CASCADE, related_name="received_messages")
    client_id = models.UUIDField()
    body = models.CharField(max_length=1000)
    created_at = models.DateTimeField(auto_now_add=True)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=~models.Q(sender=models.F("recipient")), name="dm_different_users"),
            models.UniqueConstraint(fields=["sender", "client_id"], name="dm_sender_retry"),
        ]
        indexes = [
            models.Index(fields=["sender", "recipient", "-id"], name="dm_sent_pair"),
            models.Index(fields=["recipient", "sender", "-id"], name="dm_received_pair"),
            models.Index(fields=["recipient", "sender", "id"], condition=models.Q(read_at=None), name="dm_unread"),
        ]


class DirectMessageReport(models.Model):
    """Only a recipient can report a message. Only that message goes to review."""
    message = models.OneToOneField(DirectMessage, on_delete=models.CASCADE, related_name="report")
    created_at = models.DateTimeField(auto_now_add=True)
    reviewed = models.BooleanField(default=False)


class PostComment(models.Model):
    """A reply on a post, or on another reply.

    Exactly one level of nesting. `parent` must itself be top level, so a
    thread is a comment and the replies under it rather than a tree that
    indents off the side of a phone and that nobody can follow. Deeper
    conversations still work -- a reply naming who it answers reads no worse
    than a fourth indent, and it stays legible.
    """

    post = models.ForeignKey(
        Post,
        on_delete=models.CASCADE,
        related_name="comments",
    )
    author = models.ForeignKey(
        RepbaseUser,
        on_delete=models.CASCADE,
        related_name="post_comments",
    )
    #: Null for a top-level comment. A reply to a reply is refused by the
    #: serializer rather than silently re-parented, so the client is told.
    parent = models.ForeignKey(
        "self",
        on_delete=models.CASCADE,
        related_name="replies",
        null=True,
        blank=True,
    )
    body = models.TextField(max_length=1000)
    is_hidden = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        #: Oldest first, which is how a conversation reads. Ties broken by id
        #: so a page boundary means the same thing on the next request.
        ordering = ["created_at", "id"]
        indexes = [
            models.Index(fields=["post", "created_at"]),
            # One person's recent comments, read as interest by the For You
            # page.
            models.Index(fields=["author", "-created_at"]),
        ]

    def __str__(self):
        return f"comment on post {self.post_id}"


class CommentReport(models.Model):
    """Private moderator queue, deduplicated per reporter and comment."""
    comment = models.ForeignKey(PostComment, on_delete=models.CASCADE, related_name='reports')
    reporter = models.ForeignKey(RepbaseUser, on_delete=models.CASCADE, related_name='comment_reports')
    reason = models.CharField(max_length=20, choices=PostReport.Reason.choices)
    detail = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey('auth.User', on_delete=models.SET_NULL, null=True, blank=True)
    resolution = models.CharField(max_length=20, choices=PostReport.Resolution.choices, blank=True)

    class Meta:
        ordering = ['created_at', 'id']
        constraints = [models.UniqueConstraint(fields=['comment', 'reporter'], name='one_comment_report_per_person')]
        indexes = [models.Index(fields=['reviewed_at', 'created_at'], name='comment_report_review_idx')]


class PostView(models.Model):
    """One reader's history with one post, folded into a single row.

    A row per viewer and post rather than a row per impression. The For You
    ranking asks three things of this table -- has this person seen it, did
    they stay, did they skip it -- and each of those is a property of the
    pair, not of every scroll past. A row per impression would grow with how
    long people scroll; this grows with how much there is to see.

    What the client reports is bounded and summed, never trusted to set a
    total. A client can claim it lingered, and that claim moves its own
    recommendations; it cannot reach anyone else's except through the
    smoothed rates below, where one reader is one of many.
    """

    class Surface(models.TextChoices):
        FOR_YOU = "for_you", "For You"
        FOLLOWING = "following", "Following"
        DISCOVER = "discover", "Discover"
        PROFILE = "profile", "Profile"
        OTHER = "other", "Other"

    viewer = models.ForeignKey(
        RepbaseUser, on_delete=models.CASCADE, related_name="post_views"
    )
    post = models.ForeignKey(Post, on_delete=models.CASCADE, related_name="views")
    view_count = models.PositiveIntegerField(default=0)
    #: Time on screen, summed over every viewing.
    total_dwell_ms = models.PositiveBigIntegerField(default=0)
    #: The furthest into the post's clip this reader got, in one viewing.
    #: Null when no viewing reported any watching.
    max_watch_ms = models.PositiveIntegerField(null=True, blank=True)
    #: Watched the clip to the end at least once.
    completed = models.BooleanField(default=False)
    #: The most recent viewing was a scroll past. Recomputed on each one, so
    #: coming back to something later and staying clears it.
    skipped = models.BooleanField(default=False)
    #: Where it was first seen. Lets quality be measured per surface: a like on
    #: something the For You page put in front of somebody is a signal about
    #: the ranking; a like on a friend's post is not.
    surface = models.CharField(
        max_length=20, choices=Surface.choices, default=Surface.OTHER
    )
    #: Why the For You page showed it, when that is where it was first seen:
    #: one of `core.recommendations.REASONS`, or blank. Recorded by the
    #: server from what it served, never taken from the client, so the
    #: report can say whether discovery or similar taste is earning its slots.
    reason = models.CharField(max_length=20, blank=True, default="")
    #: What the For You ranking knew about this post for this reader when it
    #: first showed it -- the score's parts before weighting, and the slot
    #: -- as a list of numbers in `core.ranking_model.FEATURES` order. What
    #: the learned ranking model is trained on, against what the reader then
    #: did. Recorded by the server, never taken from the client; kept and
    #: deleted with the row, so it lives no longer than the viewing history
    #: it belongs to.
    features = models.JSONField(null=True, blank=True, default=None)
    #: How it came to be served, written with `features` and before anything
    #: the reader did with it: the feature version, which ranking and model
    #: served it, where on the page, from which candidate sources, whether
    #: it was an exploration slot, and its format. Kept and cleared with
    #: `features`. See `core.ranking_model.serving_context`.
    served = models.JSONField(null=True, blank=True, default=None)
    first_seen_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(default=timezone.now)

    # ---- Measured attention (summaries, schema version 2; `core.attention`).
    #
    # Kept apart from `max_watch_ms` and `completed` above, which are what a
    # version 1 client reports: the furthest position its player reached,
    # which seeking forward reaches without anything being watched. Nothing
    # a version 1 client sends is ever written to the columns below, so the
    # two kinds of evidence are never added together.
    #
    # Null means the measurement does not apply -- a photo has no playback --
    # which is a different thing from a clip nobody played.

    #: Exposures of at least a second: an impression that counts.
    qualified_views = models.PositiveIntegerField(default=0, db_default=0)
    #: Time on screen in the foreground with nothing covering the card.
    active_dwell_ms = models.PositiveBigIntegerField(default=0, db_default=0)
    #: Time the clip was actually playing, summed. Not buffering or paused.
    playback_ms = models.PositiveBigIntegerField(null=True, blank=True)
    #: The most of the clip actually played in one exposure, as the length
    #: of the union of the intervals played. Seeking adds nothing to it.
    coverage_ms = models.PositiveIntegerField(null=True, blank=True)
    #: Time spent playing parts already played, summed, and capped at three
    #: times the clip so a loop left running cannot grow it without end.
    rewatch_ms = models.PositiveBigIntegerField(null=True, blank=True)
    #: Played to its natural end with at least nine tenths of it covered.
    watched_through = models.BooleanField(default=False, db_default=False)
    #: The workout or recipe sheet: how often opened, and time spent in it.
    attachment_opens = models.PositiveIntegerField(default=0, db_default=0)
    attachment_read_ms = models.PositiveBigIntegerField(default=0, db_default=0)
    #: Exposures whose clip failed to start or stalled out. Counted so a
    #: broken player is never read as a reader's dislike.
    playback_failures = models.PositiveIntegerField(default=0, db_default=0)
    #: When the latest exposure recorded here ended, by the device's report
    #: (bounded on arrival), and which exposure it was. `skipped` belongs to
    #: that exposure: a batch delayed on a train does not overwrite what the
    #: reader did after it.
    last_observed_at = models.DateTimeField(null=True, blank=True)
    last_observed_key = models.CharField(max_length=48, blank=True, default="", db_default="")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("viewer", "post"), name="one_view_row_per_pair")
        ]
        indexes = [
            models.Index(fields=("viewer", "-last_seen_at")),
            models.Index(fields=("surface", "first_seen_at")),
            # What the retention sweep walks: oldest first, whoever it was.
            models.Index(fields=("last_seen_at",), name="postview_last_seen"),
        ]

    def __str__(self):
        return f"{self.viewer_id} viewed post {self.post_id}"


class ImpressionBatchReceipt(models.Model):
    """One batch of attention summaries that has been added to PostView.

    Written in the transaction that adds the batch, so a batch sent again --
    the answer was lost, the app was killed mid-flush -- finds this row and
    adds nothing a second time. Kept for a week, well past the 24 hours a
    device holds a batch for retry (`prune_expired_rows`).
    """

    viewer = models.ForeignKey(
        RepbaseUser, on_delete=models.CASCADE, related_name="impression_receipts"
    )
    batch_id = models.UUIDField()
    #: What the first delivery answered, so a retry answers the same.
    recorded = models.PositiveSmallIntegerField(default=0)
    received_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        constraints = [
            # Per account: an id is random on the device, and one account
            # must not be able to spend another's.
            models.UniqueConstraint(fields=("viewer", "batch_id"), name="one_receipt_per_batch")
        ]


#: How long a receipt is kept. Twice the retry window with room to spare.
IMPRESSION_RECEIPT_DAYS = 7


class PostFeedback(models.Model):
    """A reader telling the For You page what they think of something like
    this post.

    Explicit, and kept apart from views, because these are the clearest
    signals there are and they have to be undoable: a button pressed by
    mistake has to come back off. One row per reader and post, so the three
    are mutually exclusive -- saying "more like this" about a post you had
    marked "not interested" replaces it.

    - **not interested**: this post, and posts like it and its author, less.
    - **fewer like this**: posts like it less -- its kind of content, much
      more than its author.
    - **more like this**: posts like it, and to a lesser degree its author,
      more.
    """

    class Kind(models.TextChoices):
        NOT_INTERESTED = "not_interested", "Not interested"
        FEWER = "fewer_like_this", "Show fewer like this"
        MORE = "more_like_this", "Show more like this"

    #: The kinds that turn a post down: it leaves the reader's page, and it
    #: counts against the post with everybody (`core.recommendations`).
    REJECTING = (Kind.NOT_INTERESTED, Kind.FEWER)

    viewer = models.ForeignKey(
        RepbaseUser, on_delete=models.CASCADE, related_name="post_feedback"
    )
    post = models.ForeignKey(Post, on_delete=models.CASCADE, related_name="feedback")
    kind = models.CharField(
        max_length=20, choices=Kind.choices, default=Kind.NOT_INTERESTED
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("viewer", "post"), name="one_feedback_per_pair")
        ]
        indexes = [
            models.Index(fields=("viewer", "-created_at")),
            models.Index(fields=("created_at",), name="postfeedback_created"),
        ]

    def __str__(self):
        return f"{self.viewer_id}: {self.kind} on post {self.post_id}"


#: How long viewing history and "not interested" are kept. The ranking reads
#: back this far and no further, so nothing older does anything but sit there
#: describing what somebody once looked at. `prune_expired_rows` deletes it.
RECOMMENDATION_HISTORY_DAYS = 90


def recommendation_history_days():
    """The retention in force: RECOMMENDATION_HISTORY_DAYS, or a shorter
    policy chosen with the setting of the same name. Never longer -- the
    ranking reads back no further than the constant, and a larger number
    would only keep what nothing uses."""
    from django.conf import settings

    chosen = getattr(settings, "RECOMMENDATION_HISTORY_DAYS", None)
    if not chosen:
        return RECOMMENDATION_HISTORY_DAYS
    return max(1, min(int(chosen), RECOMMENDATION_HISTORY_DAYS))


#: How long what the ranking knew about a served post -- the per-exposure
#: training sample, `PostView.features` -- is kept. Shorter than the viewing
#: history it sits on: the history is needed to avoid repeating a post, the
#: sample only to train on, and two weeks of it is what training reads.
TRAINING_SAMPLE_DAYS = 14

#: How long a dismissed suggestion stays dismissed. Long enough that the same
#: face does not come back next week; not so long that someone you had no
#: reason to follow in March can never be suggested again.
SUGGESTION_DISMISSAL_DAYS = 180


class RecommendationPreferences(models.Model):
    """How somebody wants their For You page made.

    A row only once they change something: every default is what the page
    does anyway, and the ranking reads an unsaved instance when there is no
    row, so opening the page never writes.
    """

    viewer = models.OneToOneField(
        RepbaseUser, on_delete=models.CASCADE, related_name="recommendation_preferences"
    )
    #: Off means the page stops using what the reader does -- likes, views,
    #: follows, onboarding answers -- and orders posts by quality, popularity
    #: and freshness alone. What they have already seen is still moved down,
    #: and what they hid stays hidden.
    personalized = models.BooleanField(default=True)
    #: Topics never to be shown, from `core.recommendations.HIDEABLE_TOPICS`.
    #: A list of strings rather than rows: there are eight, and the whole set
    #: is read and written at once.
    hidden_topics = models.JSONField(default=list, blank=True)
    #: Topics the reader added as interests of their own, from
    #: `core.recommendations.addable_topics`. They count as though named
    #: during onboarding, and are shown as the reader's own choice.
    added_topics = models.JSONField(default=list, blank=True)
    #: Everything the reader did before this stops counting as taste. Set by
    #: "start fresh", which also deletes their viewing history -- that exists
    #: only to make recommendations. Likes and comments are not deleted: they
    #: are the reader's own content, shown to other people, and simply stop
    #: counting toward the page.
    history_cleared_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"recommendation preferences for {self.viewer_id}"


class PostEngagementStats(models.Model):
    """One post's standing with everybody, kept up to date by a job.

    The same figures `core.recommendations.engagement_for` works out --
    every action as rows and as trusted people, views, long views,
    completions, scroll-pasts and "not interested" -- written down by
    `refresh_feed_stats` (on a timer, every few minutes) instead of worked out
    during somebody's request. The ranking reads a row while it is fresh and
    of the current shape, and works the figures out itself otherwise, so a
    stopped job slows the page down rather than breaking it.

    Counts and rates about a post, never about who: nothing here names a
    viewer or says what any one person did.
    """

    post = models.OneToOneField(
        Post, on_delete=models.CASCADE, primary_key=True, related_name="engagement_stats"
    )
    likes = models.PositiveIntegerField(default=0)
    comments = models.PositiveIntegerField(default=0)
    shares = models.PositiveIntegerField(default=0)
    saves = models.PositiveIntegerField(default=0)
    impressions = models.PositiveIntegerField(default=0)
    long_views = models.PositiveIntegerField(default=0)
    completions = models.PositiveIntegerField(default=0)
    trusted_likes = models.FloatField(default=0)
    trusted_comments = models.FloatField(default=0)
    trusted_shares = models.FloatField(default=0)
    trusted_saves = models.FloatField(default=0)
    skips = models.FloatField(default=0)
    dismissals = models.FloatField(default=0)
    #: The shape of the counting that wrote this row. A row written by an
    #: older way of counting is never read as this one.
    version = models.PositiveSmallIntegerField(default=1)
    computed_at = models.DateTimeField(db_index=True)

    def __str__(self):
        return f"stats for post {self.post_id}"


class RankingModel(models.Model):
    """A ranking model learned from what people did with what For You
    showed them (`core.ranking_model`).

    Two logistic regressions over the same features -- how likely a reader is
    to engage with a post (like, comment, save, share, "more like this"), and
    how likely to turn it down (scroll past, "not interested", "fewer like
    this") -- with the feature scaling they were trained with, and how well
    they did on readers held out of training. Aggregate numbers only: nothing
    here names a reader or a post.

    At most one is active. `train_ranking_model` makes a new one active only
    when it beat the rules on the held-out readers.
    """

    created_at = models.DateTimeField(auto_now_add=True)
    #: The feature names, in order, that the lists below follow.
    features = models.JSONField(default=list)
    means = models.JSONField(default=list)
    scales = models.JSONField(default=list)
    engage_weights = models.JSONField(default=list)
    engage_bias = models.FloatField(default=0.0)
    reject_weights = models.JSONField(default=list)
    reject_bias = models.FloatField(default=0.0)
    #: Sample counts and held-out quality, the rules' included.
    metrics = models.JSONField(default=dict)
    is_active = models.BooleanField(default=False)

    class Meta:
        ordering = ("-created_at", "-id")
        constraints = [
            models.UniqueConstraint(
                fields=("is_active",), condition=models.Q(is_active=True), name="one_active_ranking_model"
            )
        ]

    def __str__(self):
        return f"ranking model {self.pk} ({'active' if self.is_active else 'inactive'})"


class SuggestionDismissal(models.Model):
    """A reader saying "not this person" to a suggested account.

    Kept for SUGGESTION_DISMISSAL_DAYS, then pruned. Only ever read to leave
    that person out of the reader's own suggestions; nobody is told.
    """

    viewer = models.ForeignKey(
        RepbaseUser, on_delete=models.CASCADE, related_name="dismissed_suggestions"
    )
    person = models.ForeignKey(RepbaseUser, on_delete=models.CASCADE, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("viewer", "person"), name="one_dismissal_per_pair")
        ]
        indexes = [models.Index(fields=("viewer", "-created_at"))]

    def __str__(self):
        return f"{self.viewer_id} dismissed suggestion {self.person_id}"


#: How many questions one profile may answer. Three keeps a profile readable
#: at a glance and makes choosing them an act of expression in itself; twelve
#: answered questions is a form, not a profile.
#: One per platform, and there are six platforms. Stated rather than left to
#: the unique constraint so a request carrying two hundred rows is refused
#: before any of it is looked at.
MAX_PROFILE_SOCIAL_LINKS = 6

#: Long enough for a real profile URL with a query on it, short enough that a
#: pasted tracking monster is refused rather than stored.
MAX_SOCIAL_LINK_URL_LENGTH = 300
MAX_SOCIAL_LINK_HANDLE_LENGTH = 100

#: What a handle may contain.
#:
#: Deliberately narrow. A handle is interpolated into a URL template, so
#: anything that could carry a path, a scheme or a host out of it -- a slash, a
#: colon, a space -- is refused here rather than escaped later.
SOCIAL_HANDLE_PATTERN = re.compile(
    r"^[A-Za-z0-9._-]{1,%d}$" % MAX_SOCIAL_LINK_HANDLE_LENGTH
)

#: The hosts each platform is actually served from.
#:
#: Checked because the label is what a reader trusts before they tap: a link
#: badged Instagram that goes somewhere else is the whole problem. "website" is
#: absent on purpose -- it is the one that may point anywhere, which is what it
#: is for.
SOCIAL_LINK_HOSTS = {
    "instagram": ("instagram.com",),
    "snapchat": ("snapchat.com",),
    "tiktok": ("tiktok.com",),
    "youtube": ("youtube.com", "youtu.be"),
    #: Both, because the rename did not delete the links anybody already saved.
    "x": ("x.com", "twitter.com"),
}

#: How a bare handle becomes a URL. "website" has no entry: no template turns a
#: word into somebody own site.
SOCIAL_LINK_HANDLE_URLS = {
    "instagram": "https://www.instagram.com/{handle}",
    "snapchat": "https://www.snapchat.com/add/{handle}",
    "tiktok": "https://www.tiktok.com/@{handle}",
    "youtube": "https://www.youtube.com/@{handle}",
    "x": "https://x.com/{handle}",
}


class SocialLinkError(ValueError):
    """A link that cannot be made safe, carrying a sentence fit to show."""


def normalise_social_link(platform, value):
    """Turn what somebody typed into a canonical https URL, and a handle.

    Both forms are accepted because both are what people have to hand: the
    address bar gives a URL, the app own profile page gives a handle. Returns
    ``(url, handle)``; the handle is ``""`` when there is none worth keeping.

    Refusal-first throughout. A profile link is a tap that leaves the app, so
    anything not provably an ordinary https web address is rejected rather than
    cleaned up and hoped about.
    """
    raw = (value or "").strip()
    if not raw:
        raise SocialLinkError("Enter a link or a handle.")
    if len(raw) > MAX_SOCIAL_LINK_URL_LENGTH:
        raise SocialLinkError(
            f"Keep it under {MAX_SOCIAL_LINK_URL_LENGTH} characters."
        )
    # Checked on the raw text before any parsing, because a parser is exactly
    # what a crafted scheme is written to get past. javascript:, data: and
    # every other scheme fail here rather than somewhere subtler.
    head = raw.split("/")[0]
    if ":" in head and not raw.lower().startswith(("http://", "https://")):
        raise SocialLinkError("Links must start with https://.")

    # A handle looks like a handle: no dot, no slash. Anything with either is
    # an address, which somebody may simply have typed without its scheme.
    looks_like_address = "/" in raw or "." in raw

    if not looks_like_address:
        template = SOCIAL_LINK_HANDLE_URLS.get(platform)
        if template is None:
            raise SocialLinkError("Enter the full address, like https://example.com.")
        handle = raw.lstrip("@").strip()
        if not SOCIAL_HANDLE_PATTERN.match(handle):
            raise SocialLinkError(
                "A handle can use letters, numbers, dots, dashes and underscores."
            )
        return template.format(handle=handle), handle

    candidate = raw if "://" in raw else f"https://{raw.lstrip('/')}"
    parsed = urlparse(candidate)

    if parsed.scheme != "https":
        raise SocialLinkError("Links must start with https://.")
    if parsed.username or parsed.password:
        raise SocialLinkError("Remove the username from the address.")

    host = (parsed.hostname or "").lower().rstrip(".")
    if not host or "." not in host:
        raise SocialLinkError("That does not look like a web address.")
    # All-numeric is an IP literal, which no ordinary profile link is and which
    # a host allow-list cannot vouch for.
    if all(part.isdigit() for part in host.split(".")):
        raise SocialLinkError("That does not look like a web address.")

    allowed = SOCIAL_LINK_HOSTS.get(platform)
    if allowed is not None:
        if not any(host == name or host.endswith(f".{name}") for name in allowed):
            label = dict(ProfileSocialLink.Platform.choices).get(platform, platform)
            raise SocialLinkError(f"That is not a {label} address.")

    # Rebuilt rather than passed through, so what is stored is only the parts
    # that were checked. The fragment goes: it addresses a place inside a page
    # and means nothing on a profile link.
    path = parsed.path.rstrip("/")
    url = urlunparse(("https", host, path, "", parsed.query, ""))
    if len(url) > MAX_SOCIAL_LINK_URL_LENGTH:
        raise SocialLinkError(
            f"Keep it under {MAX_SOCIAL_LINK_URL_LENGTH} characters."
        )

    # The last path segment is the handle on every platform here. Kept only
    # when it looks like one, because a deep link is not a handle.
    tail = path.rsplit("/", 1)[-1].lstrip("@") if path else ""
    handle = tail if tail and SOCIAL_HANDLE_PATTERN.match(tail) else ""
    return url, handle


class ProfileSocialLink(models.Model):
    """One outbound account on somebody profile.

    A row per platform rather than six columns on the profile: which platforms
    are offered is a product decision that will keep changing, and a column
    each means a migration every time one is added, plus a table of mostly
    empty columns in between. The same reasoning as ``ProfilePrompt``, and for
    the same kind of thing.

    The URL is stored already canonical -- see ``normalise_social_link`` -- so
    nothing downstream has to trust it or check it again. ``handle`` is kept
    for the app own use and is never serialised out.
    """

    class Platform(models.TextChoices):
        INSTAGRAM = "instagram", "Instagram"
        SNAPCHAT = "snapchat", "Snapchat"
        TIKTOK = "tiktok", "TikTok"
        YOUTUBE = "youtube", "YouTube"
        X = "x", "X"
        WEBSITE = "website", "Website"

    owner = models.ForeignKey(
        RepbaseUser,
        on_delete=models.CASCADE,
        related_name="social_links",
    )
    platform = models.CharField(max_length=12, choices=Platform.choices)
    url = models.URLField(max_length=MAX_SOCIAL_LINK_URL_LENGTH)
    #: Internal. Lets an icon carry "@name" later without parsing the URL back
    #: apart, and is never sent to anybody.
    handle = models.CharField(max_length=MAX_SOCIAL_LINK_HANDLE_LENGTH, blank=True)
    position = models.PositiveSmallIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("position", "id")
        constraints = [
            # One per platform. Two Instagrams is not something anybody means
            # to have, and the profile would print the icon twice.
            models.UniqueConstraint(
                fields=("owner", "platform"),
                name="unique_social_link_per_owner",
            )
        ]

    def __str__(self):
        return f"{self.platform}: {self.url}"


MAX_PROFILE_PROMPTS = 3

#: How many lifts a profile may feature, for the same reason.
MAX_PROFILE_HIGHLIGHTS = 3


class ProfilePrompt(models.Model):
    """One question a person chose to answer on their profile.

    A row per answer rather than a column per question. Which questions exist
    is a product decision that will keep changing, and a column each would mean
    a migration every time one is added or retired, plus a table of mostly
    empty columns in between.

    The answer is short on purpose. The bio is where someone writes at length;
    these are meant to be read in a glance down a profile, and a paragraph in
    one of them makes the other two invisible.
    """

    class Question(models.TextChoices):
        # Why you train
        WHY_I_TRAIN = "why_i_train", "Why I train"
        CURRENT_GOAL = "current_goal", "What I am working towards"
        PROUDEST = "proudest", "Proudest moment in the gym"
        HARDEST_PART = "hardest_part", "The hardest part for me"
        STARTED_BECAUSE = "started_because", "I started training because"
        TRAINING_CHANGED = "training_changed", "Training changed this about me"

        # In the gym
        FAVOURITE_LIFT = "favourite_lift", "Favourite lift"
        SKIPPED_LIFT = "skipped_lift", "The lift I skip if I can"
        ONE_MORE_REP = "one_more_rep", "What gets me one more rep"
        BEST_ADVICE = "best_advice", "Best advice I have been given"
        TRAINING_TO = "training_to", "What I train to"
        GYM_PET_PEEVE = "gym_pet_peeve", "My gym pet peeve"
        WARM_UP = "warm_up", "My warm-up is"

        # Food
        PRE_WORKOUT = "pre_workout", "What I eat before training"
        POST_WORKOUT = "post_workout", "What I eat after"
        WORTH_IT = "worth_it", "Worth every calorie"
        ON_REPEAT = "on_repeat", "The meal I make on repeat"

        # Rest of your life
        REST_DAY = "rest_day", "A rest day looks like"
        OUTSIDE_GYM = "outside_gym", "Outside the gym you will find me"
        RECOVERY = "recovery", "How I actually recover"
        SUNDAY = "sunday", "My Sunday in three words"

        # Training together
        TRAINING_PARTNER = "training_partner", "Looking for a training partner who"
        SPOT_ME = "spot_me", "Ask me to spot you if"
        PARTNER_NEVER = "partner_never", "A training partner should never"

    owner = models.ForeignKey(
        RepbaseUser,
        on_delete=models.CASCADE,
        related_name="prompts",
    )
    question = models.CharField(max_length=24, choices=Question.choices)
    answer = models.CharField(max_length=140)
    position = models.PositiveSmallIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("position", "id")
        constraints = [
            # One answer per question. Answering the same one twice is not a
            # thing anybody means to do, and the profile would print it twice.
            models.UniqueConstraint(
                fields=("owner", "question"),
                name="unique_prompt_per_owner",
            )
        ]

    def __str__(self):
        return f"{self.owner}: {self.get_question_display()}"


#: Which exercise names count as each lift when reading a best set out of
#: somebody's logs. Matched loosely on purpose: people name the same movement
#: "Bench Press", "Barbell Bench" and "Flat Bench", and a profile that says
#: nothing because the name did not match exactly is worse than one that
#: occasionally matches a close cousin.
LIFT_KEYWORDS = {
    "bench": "bench",
    "squat": "squat",
    "deadlift": "deadlift",
}


class ProfileHighlight(models.Model):
    """One of the three lifts, and what this person has to show for it.

    Three fixed lifts rather than any exercise: the point of a featured lift is
    comparison, and a number is only comparable against the same movement. Two
    profiles showing "Incline Chest" and "Lateral Raises" tell a reader nothing
    about which of them is stronger.

    The figure comes from one of two places. Left alone it is read out of that
    person's own finished sessions whenever the profile is drawn, so it keeps
    up on its own -- beat it next week and the profile says so without being
    edited, and the claim is one the database can check. Typed in, it is
    whatever they say it is, and the response says so: a number nobody logged
    must not be dressed up as one that was.
    """

    class Lift(models.TextChoices):
        BENCH = "bench", "Bench Press"
        SQUAT = "squat", "Squat"
        DEADLIFT = "deadlift", "Deadlift"

    owner = models.ForeignKey(
        RepbaseUser,
        on_delete=models.CASCADE,
        related_name="highlights",
    )
    lift = models.CharField(max_length=10, choices=Lift.choices)
    #: Typed in rather than logged. Both or neither: half of a set is not a
    #: set, and "225 lb for an unknown number of reps" says less than nothing.
    manual_weight_kg = models.DecimalField(
        max_digits=7,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
    )
    manual_reps = models.PositiveIntegerField(null=True, blank=True)
    position = models.PositiveSmallIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("position", "id")
        constraints = [
            models.UniqueConstraint(
                fields=("owner", "lift"),
                name="unique_highlight_lift_per_owner",
            ),
            # Both or neither, in the database as well as the serializer.
            models.CheckConstraint(
                condition=(
                    models.Q(manual_weight_kg__isnull=True, manual_reps__isnull=True)
                    | models.Q(manual_weight_kg__isnull=False, manual_reps__isnull=False)
                ),
                name="manual_highlight_is_whole",
            ),
        ]

    def __str__(self):
        return f"{self.owner}: {self.get_lift_display()}"


def best_set_for(owner, lift):
    """The heaviest set this person has logged of one of the three lifts.

    Heaviest, with reps breaking the tie: that is the pair someone quotes when
    asked what they lift, and it is what a card has room to print.

    Matched on the exercise's name, because the app lets people name their own
    movements and there is no canonical bench press row to point at. Loose
    enough to catch "Barbell Bench Press", loose enough to catch "Romanian
    Deadlift" too -- which is the price of not making everybody pick their
    lifts off a fixed list before they can log anything.

    Only from finished sessions. A session still in progress has numbers in it
    that may yet be corrected, and a profile is not the place to find out
    somebody mistyped a weight two minutes ago.

    Never a warm-up. Somebody who warms up with a heavy single before their
    working sets has not shown that single off as what they lift, and a
    profile should quote the sets they would quote.

    Returns None when nothing matches, which is the ordinary state of a
    highlight on somebody who has not logged that lift here.
    """
    keyword = LIFT_KEYWORDS.get(lift)
    if keyword is None:
        return None
    return (
        SetEntry.objects.filter(
            session_exercise__session__repbase_user=owner,
            session_exercise__session__status=WorkoutSession.Status.COMPLETED,
            session_exercise__exercise__name__icontains=keyword,
            weight_kg__isnull=False,
            reps__isnull=False,
        )
        .exclude(set_type=SetType.WARMUP)
        .select_related("session_exercise__session", "session_exercise__exercise")
        .order_by("-weight_kg", "-reps")
        .first()
    )


def zone_for(profile):
    """The tzinfo for a profile, falling back to UTC.

    A zone name the platform does not recognise is not worth a 500 on every
    request that needs a date; UTC is what the answer was before anyone set
    one, so it is what an unusable value degrades to.
    """
    name = getattr(profile, "time_zone", "") or "UTC"
    try:
        return ZoneInfo(name)
    except Exception:
        return ZoneInfo("UTC")


def today_for(profile):
    """The date it is where this person is.

    `timezone.localdate()` answers with the server's day, and the server keeps
    UTC. For a user in US Central that rolls over at seven in the evening, so
    an evening workout was filed under tomorrow, a rotation advanced a day
    early, and food logged after dinner landed on the wrong date. Anything
    deriving a date from "now" has to ask this instead.
    """
    return timezone.localtime(timezone.now(), zone_for(profile)).date()


# A planned workout is two records: the planner task somebody meant to do, and
# the session saying they did. These three tie them together, and they live
# here rather than in views because the serializer needs the last one and
# serializers cannot import views.


def training_day_of(session):
    """The day a session's training belongs to, in its owner's own zone.

    The day it *began*: a workout running past midnight is one evening's
    training, not two days of it. And in the owner's zone rather than the
    server's, which keeps UTC -- asking in server time files an evening
    session under tomorrow, which is the mistake `today_for` exists for.

    None when the session never started and never ended, which records no
    training and so belongs to no day.
    """
    began = session.started_at or session.ended_at
    if began is None:
        return None
    return timezone.localtime(began, zone_for(session.repbase_user)).date()


def planner_tasks_for(session):
    """The planner tasks standing for this session's training."""
    day = training_day_of(session)
    if not session.workout_id or day is None:
        return PlannerEntry.objects.none()
    return PlannerEntry.objects.filter(
        owner=session.repbase_user,
        workout_id=session.workout_id,
        scheduled_date=day,
        kind=PlannerEntry.Kind.TASK,
    )


def completed_sessions_for(entry):
    """The finished sessions that say this task's workout was trained.

    The inverse of `planner_tasks_for`, and the reason a tick cannot argue
    with a session. Bounded to a day either side in UTC before the exact
    per-session comparison, because no zone is offset far enough for a local
    day's training to have started outside that window.
    """
    if entry.workout_id is None or entry.scheduled_date is None:
        return []
    candidates = WorkoutSession.objects.filter(
        repbase_user=entry.owner,
        workout_id=entry.workout_id,
        status=WorkoutSession.Status.COMPLETED,
        started_at__date__gte=entry.scheduled_date - timedelta(days=1),
        started_at__date__lte=entry.scheduled_date + timedelta(days=1),
    ).select_related("repbase_user")
    return [s for s in candidates if training_day_of(s) == entry.scheduled_date]


class Personalization(models.Model):
    """What somebody said they wanted from Repbase when they first opened it.

    The flow asked five questions and then wrote the answers to UserDefaults,
    which meant they belonged to a phone rather than to a person: gone on
    reinstall, absent on a second device, and invisible to the server that was
    supposed to use them. Asking somebody what they want and then not keeping
    it is worse than not asking.

    The values are stored as the strings the app already uses, and the choices
    are not constrained here. A list of intents is a product decision that
    will change more often than a migration should, and a stored answer that
    no longer appears in the app is a dead string rather than a broken row.

    One per account, like nutrition goals.

    Two answers have been removed rather than kept against a future use.
    "Intents" was asked twice, on two different pages, in two different
    wordings, and set the same field both times. "Experience" was collected to
    "tune language and suggested starting points", which was never built and is
    a content project rather than a feature. Both were stored, neither was ever
    read, and a question nobody acts on costs more than it saves: it makes the
    questions that do something look decorative too.
    """

    repbase_user = models.OneToOneField(
        "core.RepbaseUser",
        on_delete=models.CASCADE,
        related_name="personalization",
    )
    #: The disciplines they train.
    training_types = models.JSONField(default=list, blank=True)
    #: Sessions a week they are aiming at. Drives the weekly goal.
    weekly_target = models.PositiveSmallIntegerField(default=3)
    #: Which chapter home opens on.
    emphasis = models.CharField(max_length=40, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"personalization for {self.repbase_user_id}"


class FoodSearchCache(models.Model):
    """Provider-prefixed food catalogue responses and shared request gates.

    Open Food Facts limits requests by IP. Cached results avoid spending the
    shared allowance. Provider prefixes prevent old USDA responses from being
    reused. Gate rows contain only the next permitted request timestamp.

    Two clocks, deliberately far apart: LIFETIME decides when an answer is
    re-fetched, RETENTION decides when the row is deleted. See both below.
    """

    #: When an answer stops being worth trusting and is fetched again.
    #:
    #: Community product data can change; users should verify the label.
    LIFETIME = timedelta(days=7)

    #: When a row stops being worth keeping at all, which is a different
    #: question and a much later answer.
    #:
    #: Past LIFETIME a row is stale but not useless: when Open Food Facts
    #: cannot be reached, the search endpoint serves the stale payload rather
    #: than failing, because a week-old calorie count for oats is still the
    #: calorie count for oats. Pruning on LIFETIME would quietly delete that
    #: fallback and nobody would find out until an outage.
    #:
    #: So retention is keyed on how long ago the term was last worth
    #: fetching. fetched_at refreshes whenever a search misses or goes stale,
    #: which means a term people keep searching keeps its row and a term
    #: somebody typed once in March does not. That distinction is the whole
    #: point: the table grows by distinct terms, not by traffic.
    RETENTION = timedelta(days=90)

    #: Case- and space-folded, so "Chicken  Breast" and "chicken breast" are
    #: one entry rather than two.
    term = models.CharField(max_length=200, unique=True)
    payload = models.JSONField()
    fetched_at = models.DateTimeField(auto_now=True, db_index=True)

    class Meta:
        ordering = ("-fetched_at",)

    def __str__(self):
        return self.term

    @property
    def is_fresh(self):
        return timezone.now() - self.fetched_at < self.LIFETIME

    @classmethod
    def prune(cls, now=None):
        """Drop terms nobody has looked up in a long time. Returns the count."""
        current = now or timezone.now()
        abandoned, _ = cls.objects.filter(
            term__startswith="off:lease:", fetched_at__lt=current - timedelta(minutes=2)
        ).delete()
        cutoff = current - cls.RETENTION
        deleted, _ = cls.objects.filter(fetched_at__lt=cutoff).delete()
        return deleted + abandoned

    @staticmethod
    def normalize(term):
        return " ".join((term or "").split()).lower()


class PasswordResetCode(models.Model):
    """A short code emailed to someone who cannot sign in.

    Hashed, never stored in the clear: a six digit code is guessable enough
    that a database dump containing live ones would be worth stealing, and
    there is no reason the server ever needs to read it back.

    Short-lived and single use. The attempt counter is what makes six digits
    defensible — a million codes is a lot to a person and nothing to a script,
    so the ceiling is on tries rather than on the keyspace.
    """

    #: How long a code is good for. Long enough to switch to a mail app and
    #: back, short enough that a code left in an inbox is not a standing key.
    LIFETIME = timedelta(minutes=15)
    #: Wrong guesses before the code is spent. Someone mistyping needs two or
    #: three; anything past five is not typing.
    MAX_ATTEMPTS = 5

    user = models.ForeignKey(
        "auth.User",
        on_delete=models.CASCADE,
        related_name="password_reset_codes",
    )
    code_hash = models.CharField(max_length=255)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    #: Set when the code is spent, whether by being used or by being guessed
    #: at too often. Either way it cannot be used again.
    used_at = models.DateTimeField(null=True, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ("-created_at",)
        indexes = [models.Index(fields=("user", "-created_at"))]

    def __str__(self):
        return f"reset code for {self.user_id}"

    @property
    def is_live(self):
        return (
            self.used_at is None
            and self.attempts < self.MAX_ATTEMPTS
            and timezone.now() < self.expires_at
        )


# Imported after planner/follow/block models so invitations remain separate
# from the owner-only task API and their relationship signals are registered.
from .calendar_sharing_models import CalendarShare, CalendarShareExclusion  # noqa: E402,F401
