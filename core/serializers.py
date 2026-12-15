from datetime import datetime, timedelta, timezone as datetime_timezone

import base64
import io
import itertools
import binascii
from decimal import Decimal
from zoneinfo import available_timezones

from django.conf import settings
from django.contrib.auth import authenticate, get_user_model, password_validation
from django.contrib.auth.validators import ASCIIUsernameValidator
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import F, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers

from drf_spectacular.utils import extend_schema_field

from . import rollout
from . import models as core_models
from .activities import (
    ACTIVITIES,
    DEFAULT_ACTIVITY,
    LEGACY_DEFAULT_ACTIVITY,
    ActivityDetailsError,
    clean_activity_details,
)
from .media import signed_media_url
from .moderation import check_public_content
from .cookbook_serializers import PostCookbookSerializer
from .params import MAX_ID
from .food_nutrition import FOOD_METADATA_FIELDS, FoodMetadataSerializerMixin
from .uploads import check_image_dimensions, without_metadata
from .recommendations import MAX_ADDED_TOPICS
from .throttles import FailedSignInLimit
from .health_serializers import HealthWorkoutSummarySerializer, HealthWorkoutImportSerializer, HealthImportResultSerializer


class SessionFinishSerializer(serializers.Serializer):
    ended_at = serializers.DateTimeField(required=False, help_text="Original device finish time; omit for server time.")

    def validate_ended_at(self, value):
        if value > timezone.now():
            raise serializers.ValidationError("Finish time cannot be in the future.")
        return value


from .models import (
    CardioMachine,
    completed_sessions_for,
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
    EVENT_CATEGORIES,
    FoodEntry,
    FoodMeal,
    Gym,
    NutritionGoal,
    Personalization,
    SavedFoodIngredient,
    SavedFoodMeal,
    Sound,
    UserDiscipline,
    MAX_PROFILE_SOCIAL_LINKS,
    PlannerEntry,
    PlannerRecurrence,
    PostReport,
    ProfileSocialLink,
    SocialLinkError,
    normalise_social_link,
    TASK_CATEGORIES,
    WorkoutRecurrence,
    WorkoutSchedule,
    WorkoutSession,
    WorkoutTemplate,
    MAX_FOOD_MEALS_PER_DAY,
    MAX_PLANNER_DURATION_MINUTES,
    MIN_PLANNER_DURATION_MINUTES,
    MAX_PROFILE_HIGHLIGHTS,
    MAX_PROFILE_PROMPTS,
    today_for,
    plan_ahead_limit,
    ProfileHighlight,
    ProfilePrompt,
    best_set_for,
    estimated_one_rep_max,
    Block,
    Follow,
    FollowRequest,
    Notification,
    Post,
    PostComment,
    PostMeal,
    PostMealEntry,
    PostPlannerEntry,
    PostVideo,
    PostView,
    PostWorkout,
    PostWorkoutExercise,
    normalize_gym_text,
)


User = get_user_model()


#: Roughly five megabytes once decoded. A profile photo has no business
#: being larger, and without a ceiling one request can exhaust memory.
MAX_PROFILE_PHOTO_BYTES = 5 * 1024 * 1024

ALLOWED_PHOTO_TYPES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/heic": ".heic",
    "image/webp": ".webp",
}


def decode_uploaded_image(raw, field="image_base64"):
    """The bytes behind a base64 image, or a validation error saying why not.

    Shared so a post's photo is refused for the same reasons, in the same
    words, as a profile's.
    """
    # Tolerate a data: URL, since it is the obvious thing to send.
    if raw.startswith("data:"):
        _, _, raw = raw.partition(",")
    try:
        decoded = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError):
        raise serializers.ValidationError({field: "This is not valid base64."})
    if not decoded:
        raise serializers.ValidationError({field: "The image is empty."})
    if len(decoded) > MAX_PROFILE_PHOTO_BYTES:
        raise serializers.ValidationError(
            {field: "That image is larger than 5 MB."}
        )
    extension = verify_is_an_image(decoded, field=field)
    # What is stored and served is the picture without the GPS fix, serial
    # numbers and captions a camera writes into it. See core.uploads.
    return without_metadata(decoded, extension, field=field)


#: What Pillow calls each format, mapped to the extension it should be stored
#: under. Keyed on Pillow's own name rather than on a MIME type, because
#: Pillow is the thing that read the bytes.
PILLOW_FORMAT_EXTENSIONS = {
    "JPEG": ".jpg",
    "PNG": ".png",
    "HEIF": ".heic",
    "WEBP": ".webp",
}


def verify_is_an_image(decoded, field="image_base64"):
    """Open the bytes and return the extension they deserve.

    `content_type` is a label the client chose; this is what the file is. A
    JPEG announced as a PNG was previously written to disk as `.png`, and
    something that was not an image at all was written as whatever it claimed.

    `Image.verify()` reads the header and checksums without decoding the
    pixels, so a large photograph costs almost nothing here. It also leaves
    the file object unusable afterwards, which is why the image is opened
    from a fresh buffer if anything else needs it.
    """
    try:
        from PIL import Image, UnidentifiedImageError
    except ImportError:  # pragma: no cover - Pillow is a hard dependency
        return None

    try:
        with Image.open(io.BytesIO(decoded)) as image:
            detected = image.format
            # From the header, before anything is decoded. Every copy made
            # from an upload decodes all of it, and a small file can declare
            # an enormous canvas.
            check_image_dimensions(*image.size, field=field)
            image.verify()
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        raise serializers.ValidationError(
            {field: "That file is not an image we can read."}
        )

    extension = PILLOW_FORMAT_EXTENSIONS.get((detected or "").upper())
    if extension is None:
        raise serializers.ValidationError(
            {field: "That image format is not one we accept."}
        )
    return extension


class ProfilePhotoUploadSerializer(serializers.Serializer):
    """A profile photo sent as base64.

    Base64 in JSON rather than multipart: every other call this API takes is
    JSON, and keeping it that way means the generated client needs no separate
    upload path.
    """

    content_type = serializers.ChoiceField(choices=sorted(ALLOWED_PHOTO_TYPES))
    image_base64 = serializers.CharField(
        help_text="The image bytes, base64 encoded, without a data: prefix."
    )

    def validate(self, attrs):
        # The same decoding, ceilings and metadata removal a post's photo
        # gets. This used to be a copy of that code, and the copy is where a
        # fix made to one of them would have quietly not arrived.
        decoded = decode_uploaded_image(attrs["image_base64"])
        # The extension comes from the bytes, not from content_type, which is
        # only ever the client's word for what it sent.
        attrs["extension"] = verify_is_an_image(decoded)
        attrs["decoded"] = decoded
        check_public_content(image=decoded, request=self.context.get("request"))
        return attrs

    def save_to(self, profile):
        from .post_publication import replace_profile_photo

        extension = (
            self.validated_data.get("extension")
            or ALLOWED_PHOTO_TYPES[self.validated_data["content_type"]]
        )
        # Replaced, not accumulated: the previous file is queued for deletion
        # once the new one is on the row. Raises PublicationMediaError when
        # storage cannot take the file.
        return replace_profile_photo(profile, self.validated_data["decoded"], extension)


class NutritionGoalSerializer(serializers.ModelSerializer):
    class Meta:
        model = NutritionGoal
        fields = [
            "calories",
            "protein_grams",
            "carbohydrate_grams",
            "fat_grams",
            "updated_at",
        ]
        read_only_fields = ["updated_at"]


class FoodEntrySerializer(FoodMetadataSerializerMixin, serializers.ModelSerializer):
    """One food. Nutrition is per serving; totals are derived, never stored,
    so a serving count and its totals cannot drift apart."""

    total_calories = serializers.SerializerMethodField()
    total_protein_grams = serializers.SerializerMethodField()
    total_carbohydrate_grams = serializers.SerializerMethodField()
    total_fat_grams = serializers.SerializerMethodField()

    class Meta:
        model = FoodEntry
        fields = [
            "id",
            "meal",
            *FOOD_METADATA_FIELDS,
            "name",
            "servings",
            "calories",
            "protein_grams",
            "carbohydrate_grams",
            "fat_grams",
            "total_calories",
            "total_protein_grams",
            "total_carbohydrate_grams",
            "total_fat_grams",
            "position",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]

    def validate_name(self, value):
        name = value.strip()
        if not name:
            raise serializers.ValidationError("Give the food a name.")
        return name

    def validate_meal(self, value):
        if value.owner_id != self.context["request"].user.repbase_profile.id:
            raise serializers.ValidationError("That meal belongs to someone else.")
        return value

    def _total(self, entry, field):
        return NUTRITION_DECIMAL.to_representation(
            (getattr(entry, field) or Decimal("0")) * (entry.servings or Decimal("0"))
        )

    @extend_schema_field(serializers.DecimalField(max_digits=10, decimal_places=2))
    def get_total_calories(self, entry):
        return self._total(entry, "calories")

    @extend_schema_field(serializers.DecimalField(max_digits=10, decimal_places=2))
    def get_total_protein_grams(self, entry):
        return self._total(entry, "protein_grams")

    @extend_schema_field(serializers.DecimalField(max_digits=10, decimal_places=2))
    def get_total_carbohydrate_grams(self, entry):
        return self._total(entry, "carbohydrate_grams")

    @extend_schema_field(serializers.DecimalField(max_digits=10, decimal_places=2))
    def get_total_fat_grams(self, entry):
        return self._total(entry, "fat_grams")


class FoodMealSerializer(serializers.ModelSerializer):
    """A meal with its foods nested, so drawing a day is one request rather
    than one per meal."""

    entries = FoodEntrySerializer(many=True, read_only=True)
    total_calories = serializers.SerializerMethodField()
    total_protein_grams = serializers.SerializerMethodField()
    total_carbohydrate_grams = serializers.SerializerMethodField()
    total_fat_grams = serializers.SerializerMethodField()

    class Meta:
        model = FoodMeal
        fields = [
            "id",
            "date",
            "name",
            "position",
            "entries",
            "total_calories",
            "total_protein_grams",
            "total_carbohydrate_grams",
            "total_fat_grams",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "entries", "created_at", "updated_at"]

    def validate_name(self, value):
        name = value.strip()
        if not name:
            raise serializers.ValidationError("Give the meal a name.")
        return name

    def _total(self, meal, field):
        total = sum(
            ((getattr(entry, field) or Decimal("0")) * (entry.servings or Decimal("0")))
            for entry in meal.entries.all()
        ) or Decimal("0")
        return NUTRITION_DECIMAL.to_representation(total)

    @extend_schema_field(serializers.DecimalField(max_digits=10, decimal_places=2))
    def get_total_calories(self, meal):
        return self._total(meal, "calories")

    @extend_schema_field(serializers.DecimalField(max_digits=10, decimal_places=2))
    def get_total_protein_grams(self, meal):
        return self._total(meal, "protein_grams")

    @extend_schema_field(serializers.DecimalField(max_digits=10, decimal_places=2))
    def get_total_carbohydrate_grams(self, meal):
        return self._total(meal, "carbohydrate_grams")

    @extend_schema_field(serializers.DecimalField(max_digits=10, decimal_places=2))
    def get_total_fat_grams(self, meal):
        return self._total(meal, "fat_grams")


class SavedFoodIngredientSerializer(FoodMetadataSerializerMixin, serializers.ModelSerializer):
    class Meta:
        model = SavedFoodIngredient
        fields = [
            "id",
            *FOOD_METADATA_FIELDS,
            "name",
            "servings",
            "calories",
            "protein_grams",
            "carbohydrate_grams",
            "fat_grams",
            "position",
        ]
        read_only_fields = ["id"]


class SavedFoodMealSerializer(serializers.ModelSerializer):
    """A reusable meal. Ingredients are written with it in one request: a
    recipe with no ingredients is not a thing anyone wants to save."""

    #: Bounded, because applying a saved meal copies every ingredient onto
    #: each of up to 31 days in one transaction.
    ingredients = SavedFoodIngredientSerializer(many=True, max_length=100, allow_empty=False)
    cookbook = serializers.IntegerField(source="cookbook_id", min_value=1, max_value=MAX_ID, required=False,
        help_text="Required on creation. Omit on edits to keep the recipe in its existing cookbook.")
    #: Declared rather than left to the model field, which is a TextField and
    #: would otherwise be exposed with no ceiling at all. The number matches
    #: the one a post's instructions are held to, so a recipe copied out of a
    #: post and one written in the editor can hold the same method.
    cooking_instructions = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=4000,
    )

    class Meta:
        model = SavedFoodMeal
        validators = []  # Name checks below are case-insensitive and rechecked under the owner lock.
        fields = [
            "id",
            "name",
            "cookbook",
            "ingredients",
            "cooking_instructions",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]

    def validate_name(self, value):
        name = value.strip()
        if not name:
            raise serializers.ValidationError("Give the saved meal a name.")
        return name

    def validate_cooking_instructions(self, value):
        return value.strip()

    def validate(self, attrs):
        owner = self.context["request"].user.repbase_profile
        if self.instance is None and "cookbook_id" not in attrs:
            raise serializers.ValidationError({"cookbook": "Choose a cookbook for this recipe."})
        name = attrs.get("name", getattr(self.instance, "name", ""))
        cookbook_id = attrs.get("cookbook_id", getattr(self.instance, "cookbook_id", None))
        clash = SavedFoodMeal.objects.filter(owner=owner, cookbook_id=cookbook_id, name__iexact=name)
        if self.instance:
            clash = clash.exclude(pk=self.instance.pk)
        if clash.exists():
            raise serializers.ValidationError(
                {"name": "You already have a recipe with this name in this cookbook."}
            )
        return attrs

    @transaction.atomic
    def create(self, validated_data):
        from .cookbooks import destination_for, lock_owner, touch
        owner = lock_owner(validated_data["owner"])
        self.validate(validated_data)
        validated_data["cookbook"] = destination_for(owner, validated_data.pop("cookbook_id"))
        ingredients = validated_data.pop("ingredients", [])
        saved = SavedFoodMeal.objects.create(**validated_data)
        self._replace_ingredients(saved, ingredients)
        touch([saved.cookbook_id])
        return saved

    @transaction.atomic
    def update(self, instance, validated_data):
        from .cookbooks import destination_for, lock_owner, touch
        lock_owner(instance.owner)
        instance = SavedFoodMeal.objects.select_for_update().get(pk=instance.pk)
        self.validate(validated_data)
        previous_cookbook = instance.cookbook_id
        validated_data["cookbook"] = destination_for(
            instance.owner, validated_data.pop("cookbook_id", instance.cookbook_id), excluding=instance.pk
        )
        ingredients = validated_data.pop("ingredients", None)
        for field, value in validated_data.items():
            setattr(instance, field, value)
        instance.save()
        if ingredients is not None:
            self._replace_ingredients(instance, ingredients)
        touch([previous_cookbook, instance.cookbook_id])
        return instance

    def _replace_ingredients(self, saved, ingredients):
        # Replaced wholesale: the client sends the recipe as it should now be.
        saved.ingredients.all().delete()
        SavedFoodIngredient.objects.bulk_create(
            [
                SavedFoodIngredient(
                    saved_meal=saved,
                    position=index + 1,
                    **{k: v for k, v in ingredient.items() if k != "position"},
                )
                for index, ingredient in enumerate(ingredients)
            ]
        )


class CopyFoodDaySerializer(serializers.Serializer):
    """Which day to copy the eating from, and which day to put it on.

    Two dates rather than "yesterday": the rule about which day is being
    repeated belongs to the screen asking, and the device knows what day it is
    for the person holding it. A server that guessed would be guessing in its
    own timezone.
    """

    source_date = serializers.DateField()
    target_date = serializers.DateField()


class ApplySavedMealSerializer(serializers.Serializer):
    """Which days to copy a saved meal into, and which meal on each of them.

    Days rather than a meal id: the screen that applies a saved meal asks for a
    set of dates and a meal number, and a day the user picked may not have that
    many meals on it yet. Naming an existing meal could not express "meal two on
    each of these three days" without the client first creating whichever meals
    it guessed were missing.

    `position` is the meal's place in the day counting from one, not its
    `position` column: a day whose second meal was deleted still has a second
    meal, and it is the one now sitting where that one was.
    """

    dates = serializers.ListField(
        child=serializers.DateField(),
        allow_empty=False,
        max_length=31,
    )
    position = serializers.IntegerField(min_value=1, max_value=MAX_FOOD_MEALS_PER_DAY)


class EnsureFoodDaySerializer(serializers.Serializer):
    """The day to open."""

    date = serializers.DateField()


class RecentFoodSerializer(FoodMetadataSerializerMixin, serializers.Serializer):
    """A food the user has logged before, for the picker."""

    name = serializers.CharField()
    servings = serializers.DecimalField(max_digits=10, decimal_places=6)
    calories = serializers.DecimalField(max_digits=8, decimal_places=2)
    protein_grams = serializers.DecimalField(max_digits=8, decimal_places=2)
    carbohydrate_grams = serializers.DecimalField(max_digits=8, decimal_places=2)
    fat_grams = serializers.DecimalField(max_digits=8, decimal_places=2)


class GymSerializer(serializers.ModelSerializer):
    """A gym, and how many people say they train there."""

    member_count = serializers.SerializerMethodField()
    #: Null on anything the app shipped with rather than a user made.
    #: Declaring the field by hand drops what the model knows -- the FK is
    #: null=True, but a serializer field defaults to allow_null=False -- so
    #: the contract promised an integer on rows that answer with null, and
    #: the generated client could not decode a seeded gym or exercise.
    created_by = serializers.PrimaryKeyRelatedField(read_only=True, allow_null=True)

    class Meta:
        model = Gym
        fields = [
            "id",
            "name",
            "city",
            "country",
            "member_count",
            "created_by",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "member_count", "created_by", "created_at", "updated_at"]

    @extend_schema_field(serializers.IntegerField())
    def get_member_count(self, gym):
        # Prefers the list view's annotation so a page of gyms costs one query
        # rather than one per row, and falls back to the property on the paths
        # that have no annotation, such as the response to creating one.
        annotated = getattr(gym, "members_here", None)
        return annotated if annotated is not None else gym.member_count

    def validate_name(self, value):
        name = value.strip()
        if not name:
            raise serializers.ValidationError("Give the gym a name.")
        return name

    def validate(self, attrs):
        # Checked here so a repeat comes back as a 400 naming the field rather
        # than the unique constraint surfacing as a 500.
        name = attrs.get("name", getattr(self.instance, "name", ""))
        city = attrs.get("city", getattr(self.instance, "city", ""))
        clash = Gym.objects.filter(
            normalized_name=normalize_gym_text(name),
            normalized_city=normalize_gym_text(city),
        )
        if self.instance:
            clash = clash.exclude(pk=self.instance.pk)
        if clash.exists():
            raise serializers.ValidationError(
                {"name": "This gym is already listed. Search for it and join it instead."}
            )
        check_public_content(attrs, request=self.context.get("request"))
        return attrs


def feed_image_url_for(post, request):
    """The card-sized photo, or the original when there is no smaller copy.

    Falling back rather than returning null is what lets this be added without
    a migration of the existing photos and without a build of the app that
    knows about it: every post that has a picture still answers with one here.
    A null would mean "no photo", and a client drawing this field would lose
    the picture on every post made before the variant existed.
    """
    return signed_media_url(post.feed_image or post.image, request)


def profile_photo_url_for(profile, request):
    """The absolute URL of an uploaded photo, or null when there is none.

    Absolute because the app talks to the API from a different origin than the
    one serving the file, and a relative path would resolve against the app.
    """
    return signed_media_url(profile.profile_photo, request)


class DisciplineListField(serializers.ListField):
    """A list of disciplines that reads a reverse relation and writes a list.

    Read and write rather than write-only: dropping it from the response would
    drop it from the schema, and so from every generated client.
    """

    def to_representation(self, value):
        if hasattr(value, "all"):
            return [row.discipline for row in value.all()]
        return super().to_representation(value)


def disciplines_for(profile):
    return [row.discipline for row in profile.disciplines.all()]


def replace_disciplines(profile, disciplines):
    """Sets the profile's disciplines to exactly this list.

    Replaced wholesale rather than merged: the app sends the complete set the
    user selected, so anything missing from it was deselected.
    """
    wanted = list(dict.fromkeys(disciplines))
    profile.disciplines.exclude(discipline__in=wanted).delete()
    existing = set(profile.disciplines.values_list("discipline", flat=True))
    UserDiscipline.objects.bulk_create(
        [
            UserDiscipline(profile=profile, discipline=discipline)
            for discipline in wanted
            if discipline not in existing
        ]
    )


#: Renders a Decimal the way DecimalField does, so a measurement has the same
#: shape here as everywhere else in the API. Deliberately not a class
#: attribute: DRF collects those as declared fields.
class ProfilePromptSerializer(serializers.Serializer):
    """One answered question, as anybody reading the profile sees it.

    `question` goes out as a plain string and the readable wording comes with
    it. A client draws the label, so a question added to the server after this
    build shipped renders correctly on it rather than failing to decode, which
    a closed enum in a response would guarantee.
    """

    question = serializers.CharField(read_only=True)
    question_label = serializers.CharField(
        source="get_question_display", read_only=True
    )
    answer = serializers.CharField(read_only=True)


class ProfilePromptWriteSerializer(serializers.Serializer):
    """One answer on its way in. Closed, unlike the response: a question the
    server does not offer is a mistake worth reporting, not a value to keep."""

    question = serializers.ChoiceField(choices=ProfilePrompt.Question.choices)
    answer = serializers.CharField(max_length=140)

    def validate_answer(self, value):
        answer = value.strip()
        if not answer:
            raise serializers.ValidationError("Write something, or remove the question.")
        # Deliberately not checked here. Three answers are saved together, and
        # checking each separately was three sequential provider calls for one
        # edit; the set is checked once in validate_prompts.
        return answer


class ProfileSocialLinkSerializer(serializers.ModelSerializer):
    """One outbound account, as everybody else sees it.

    Two fields only. The handle is the app own bookkeeping and the position is
    how the list was ordered, neither of which anybody reading a profile has
    any use for -- and the fewer fields leave here, the less there is to keep
    consistent between this and the public serialiser.
    """

    class Meta:
        model = ProfileSocialLink
        fields = ["platform", "url"]


class ProfileSocialLinkWriteSerializer(serializers.Serializer):
    """One link on the way in.

    ``url`` is a CharField rather than a URLField on purpose: it accepts a
    handle as readily as an address, and the normaliser is what decides which
    it got. A URLField here would refuse "@someone" before anything had a
    chance to turn it into a URL.
    """

    platform = serializers.ChoiceField(choices=ProfileSocialLink.Platform.choices)
    url = serializers.CharField(max_length=300, allow_blank=False)


class ProfileSocialLinksRequestSerializer(serializers.Serializer):
    """The whole set at once, like the prompts next door.

    Replace rather than patch, for the same reason: the screen behind this
    edits them together, and sending the set that should exist afterwards
    cannot leave a seventh link behind that nobody can see to delete.
    """

    social_links = serializers.ListField(
        child=ProfileSocialLinkWriteSerializer(),
        max_length=MAX_PROFILE_SOCIAL_LINKS,
        allow_empty=True,
    )

    def validate_social_links(self, value):
        platforms = [entry["platform"] for entry in value]
        if len(set(platforms)) != len(platforms):
            raise serializers.ValidationError(
                "Only one link per platform."
            )

        # Normalised here rather than in the view, so a bad link comes back as
        # a field error naming the platform it belongs to -- which is what the
        # editor needs to put the message beside the right row.
        cleaned = []
        errors = {}
        for index, entry in enumerate(value):
            try:
                url, handle = normalise_social_link(entry["platform"], entry["url"])
            except SocialLinkError as error:
                errors[index] = {"url": [str(error)]}
                continue
            cleaned.append(
                {"platform": entry["platform"], "url": url, "handle": handle}
            )
        if errors:
            raise serializers.ValidationError(errors)
        check_public_content(cleaned, request=self.context.get("request"))
        return cleaned


class ProfilePromptsRequestSerializer(serializers.Serializer):
    """The whole set at once.

    Replace rather than patch, because the screen behind this edits all three
    together: sending the set that should exist afterwards cannot leave a
    fourth answer behind that nobody can see to delete.
    """

    prompts = serializers.ListField(
        child=ProfilePromptWriteSerializer(),
        max_length=MAX_PROFILE_PROMPTS,
        allow_empty=True,
    )

    def validate_prompts(self, value):
        questions = [entry["question"] for entry in value]
        if len(set(questions)) != len(questions):
            raise serializers.ValidationError("Each question can only be answered once.")
        # One call for the whole set rather than one per answer.
        check_public_content(value, request=self.context.get("request"))
        return value


class ProfileHighlightSerializer(serializers.Serializer):
    """A featured lift and the set behind it.

    `source` is the important field. "logged" means the server read this out
    of a finished session and can point at the day; "manual" means the person
    typed it; "none" means there is nothing to show yet. A reader is told
    which, because a number nobody logged must not look like one that was.

    A plain string, not a closed enum, so a source added later does not stop an
    older build decoding the profile around it.
    """

    lift = serializers.CharField(read_only=True)
    lift_label = serializers.CharField(read_only=True)
    source = serializers.CharField(read_only=True)
    weight_kg = serializers.DecimalField(
        max_digits=7, decimal_places=2, read_only=True, allow_null=True
    )
    reps = serializers.IntegerField(read_only=True, allow_null=True)
    estimated_one_rep_max_kg = serializers.DecimalField(
        max_digits=7, decimal_places=2, read_only=True, allow_null=True
    )
    #: When it was lifted, and what it was called in the log. Both only for a
    #: logged set: a typed number has no day and no exercise behind it.
    performed_at = serializers.DateTimeField(read_only=True, allow_null=True)
    exercise_name = serializers.CharField(read_only=True, allow_null=True)


class ProfileHighlightWriteSerializer(serializers.Serializer):
    """One featured lift on its way in."""

    lift = serializers.ChoiceField(choices=ProfileHighlight.Lift.choices)
    manual_weight_kg = serializers.DecimalField(
        max_digits=7, decimal_places=2, required=False, allow_null=True,
        min_value=Decimal("0"),
    )
    manual_reps = serializers.IntegerField(
        required=False, allow_null=True, min_value=1, max_value=1000,
    )

    def validate(self, attrs):
        weight = attrs.get("manual_weight_kg")
        reps = attrs.get("manual_reps")
        # Both or neither. Half a set is not a set, and a weight with no rep
        # count says less than nothing on a profile.
        if (weight is None) != (reps is None):
            raise serializers.ValidationError(
                "Give both a weight and a rep count, or neither."
            )
        return attrs


class ProfileHighlightsRequestSerializer(serializers.Serializer):
    """Which lifts to feature, in the order they should appear."""

    highlights = serializers.ListField(
        child=ProfileHighlightWriteSerializer(),
        max_length=MAX_PROFILE_HIGHLIGHTS,
        allow_empty=True,
    )

    def validate_highlights(self, value):
        lifts = [entry["lift"] for entry in value]
        if len(set(lifts)) != len(lifts):
            raise serializers.ValidationError("Each lift can only be featured once.")
        return value


def highlight_payload(highlight):
    """One featured lift, ready to serialize.

    A logged set wins over a typed one. Somebody who types a number and then
    logs a real set of the same lift should see the real one: it is the better
    evidence, and leaving the typed number in place would quietly outrank it
    forever.

    The estimate comes back None above a dozen reps, where Epley stops meaning
    much. That rule lives in `estimated_one_rep_max` and is not repeated here.
    """
    best = best_set_for(highlight.owner, highlight.lift)

    if best is not None:
        weight, reps, source = best.weight_kg, best.reps, "logged"
        performed_at = (
            best.session_exercise.session.ended_at
            or best.session_exercise.session.created_at
        )
        # Only a built-in exercise name goes on a public profile. A custom one
        # is text the owner wrote, it has never been through moderation, and it
        # can be edited after the fact -- so a highlight would be a way to put
        # arbitrary words on a public page and change them later. Exercises the
        # app shipped with have no creator; anything else falls back to the
        # canonical lift name, which is the label the card shows anyway.
        exercise = best.session_exercise.exercise
        exercise_name = exercise.name if exercise.created_by_id is None else highlight.get_lift_display()
    elif highlight.manual_weight_kg is not None and highlight.manual_reps is not None:
        weight, reps, source = highlight.manual_weight_kg, highlight.manual_reps, "manual"
        performed_at, exercise_name = None, None
    else:
        weight, reps, source = None, None, "none"
        performed_at, exercise_name = None, None

    return {
        "lift": highlight.lift,
        "lift_label": highlight.get_lift_display(),
        "source": source,
        "weight_kg": weight,
        "reps": reps,
        "estimated_one_rep_max_kg": estimated_one_rep_max(weight, reps),
        "performed_at": performed_at,
        "exercise_name": exercise_name,
    }


PUBLIC_KILOGRAMS = serializers.DecimalField(max_digits=6, decimal_places=2)

#: Nutrition totals are derived, so they need rendering the same way a
#: DecimalField would render a stored one: as a string, not a JSON number.
NUTRITION_DECIMAL = serializers.DecimalField(max_digits=10, decimal_places=2)


class CommunityFlairField(serializers.CharField):
    """Missing reverse one-to-one records must use the declared wire default.

    DRF returns None for ObjectDoesNotExist before applying Field.default.
    Ordinary members need no AccountAccess record; serializing their profile
    must not create one or emit null for these non-nullable string fields.
    """

    def get_attribute(self, instance):
        value = super().get_attribute(instance)
        return self.get_default() if value is None else value


class PublicRepbaseUserSerializer(serializers.ModelSerializer):
    community_label = CommunityFlairField(source='user.accountaccess.public_label', read_only=True, default='')
    community_badge = CommunityFlairField(source='user.accountaccess.public_badge', read_only=True, default='')
    community_color = CommunityFlairField(source='user.accountaccess.label_color', read_only=True, default='#F65A18')
    username = serializers.CharField(source="user.username", read_only=True)
    first_name = serializers.CharField(source="user.first_name", read_only=True)
    last_name = serializers.CharField(source="user.last_name", read_only=True)
    gym_name = serializers.CharField(
        source="gym.name", read_only=True, allow_null=True, default=None
    )
    gym_city = serializers.CharField(
        source="gym.city", read_only=True, allow_null=True, default=None
    )
    height_cm = serializers.SerializerMethodField()
    weight_kg = serializers.SerializerMethodField()
    target_weight_kg = serializers.SerializerMethodField()
    profile_photo_url = serializers.SerializerMethodField()
    disciplines = serializers.SerializerMethodField()
    prompts = serializers.SerializerMethodField()
    social_links = serializers.SerializerMethodField()
    is_readable = serializers.SerializerMethodField()
    viewer_follows = serializers.SerializerMethodField()
    viewer_has_requested = serializers.SerializerMethodField()
    #: The other direction of `viewer_follows`: whether this person follows
    #: the reader. What lets a profile say "Follows you", and the button offer
    #: "Follow back" rather than a plain "Follow".
    follows_viewer = serializers.SerializerMethodField()

    #: Added to a response the app already decodes; see core.schema.
    optional_response_fields = frozenset({"follows_viewer"})

    class Meta:
        model = RepbaseUser
        fields = [
            'community_label', 'community_badge', 'community_color',
            "id",
            "username",
            "first_name",
            "last_name",
            "bio",
            "profile_photo_url",
            "disciplines",
            "prompts",
            "social_links",
            "gym",
            "gym_name",
            "gym_city",
            "height_cm",
            "weight_kg",
            "target_weight_kg",
            "shows_height",
            "shows_weight",
            "shows_target_weight",
            "is_profile_public",
            "is_readable",
            "viewer_follows",
            "viewer_has_requested",
            "follows_viewer",
            "created_at",
        ]

    #: All a profile still says once it is closed.
    #:
    #: Enough to know whose door this is and that it is shut. The name and the
    #: photo are not on the list: somebody who closes their profile has said
    #: they do not want to be looked at, and a page showing their face over
    #: the word "private" would be honouring the letter of that and not much
    #: else.
    STILL_SHOWN_WHEN_PRIVATE = frozenset({
        "id",
        "username",
        "is_profile_public",
        "is_readable",
        # Kept through the emptying, and this is the point of them. A closed
        # profile still has to tell you where you stand with it, or the button
        # on it cannot say "Requested" and would offer to ask again.
        "viewer_follows",
        "viewer_has_requested",
        # Kept for a different reason. Closing a profile withholds what the
        # profile says about its owner; whether its owner follows *you* is
        # about you, and you can already read it -- they are on your own
        # followers list, closed profile or not. Emptying it would hide
        # nothing and only make a closed profile that follows you look like a
        # stranger's.
        "follows_viewer",
        "created_at",
    })

    def to_representation(self, profile):
        """Empties a closed profile, leaving the shape of it intact.

        Emptied rather than dropped, and this is the important part: the
        generated iOS client requires every documented field to be present, so
        a key missing here is not a profile drawn as private -- it is a profile
        the app cannot decode at all, which is a crash rather than a closed
        door.

        Cleared by type rather than by naming each field, so that a field added
        to this serializer later is withheld by default and has to be named to
        escape. The other way round, every new field leaks until somebody
        remembers it.
        """
        data = super().to_representation(profile)
        if self._reader_may_read(profile):
            return data

        for key, value in data.items():
            if key in self.STILL_SHOWN_WHEN_PRIVATE:
                continue
            if isinstance(value, list):
                data[key] = []
            elif isinstance(value, bool):
                data[key] = False
            elif isinstance(value, str):
                data[key] = ""
            else:
                data[key] = None
        return data

    @extend_schema_field(serializers.BooleanField())
    def get_is_readable(self, profile):
        return self._reader_may_read(profile)

    def _reader_may_read(self, profile):
        """Whether this reader gets the profile itself or a closed door.

        Separate from `is_profile_public`, and the app needs both: closed says
        something about the profile, readable says something about the person
        reading it. A follower of a closed profile gets every field and still
        sees `is_profile_public` false, so a page that branched on that alone
        would draw the closed door over data it had been given.

        Closing a profile narrows its audience to the people already following
        rather than emptying it.
        """
        if profile.is_profile_public:
            return True
        reader = getattr(self.context.get("request"), "user", None)
        if not reader or not reader.is_authenticated:
            return False
        if profile.user_id == reader.id:
            return True
        return profile.id in self._followed_profile_ids

    @extend_schema_field(serializers.BooleanField())
    def get_viewer_follows(self, profile):
        return profile.id in self._followed_profile_ids

    @extend_schema_field(serializers.BooleanField())
    def get_viewer_has_requested(self, profile):
        return profile.id in self._requested_profile_ids

    @extend_schema_field(serializers.BooleanField())
    def get_follows_viewer(self, profile):
        # False for the reader's own profile without a special case: nobody
        # can follow themself (`follow_is_not_self`), so their own id is never
        # among their followers.
        return profile.id in self._follower_profile_ids

    @property
    def _requested_profile_ids(self):
        """Who the reader has an unanswered request out to. One query."""
        cached = self.context.get("_requested_profile_ids")
        if cached is None:
            reader = getattr(self.context.get("request"), "user", None)
            if reader and reader.is_authenticated:
                cached = set(
                    FollowRequest.objects.filter(
                        requester__user_id=reader.id
                    ).values_list("target_id", flat=True)
                )
            else:
                cached = set()
            self.context["_requested_profile_ids"] = cached
        return cached

    @property
    def _followed_profile_ids(self):
        """Who the reader follows, read once for the whole response.

        Asked per profile this would be a query per row when a list of them
        comes back. Kept in the context, which the whole response shares,
        rather than on this serializer: a repost builds a fresh serializer for
        its original's author on every row, so a cache on the instance was
        one Follow and one FollowRequest query per repost.
        """
        cached = self.context.get("_followed_profile_ids")
        if cached is None:
            reader = getattr(self.context.get("request"), "user", None)
            if reader and reader.is_authenticated:
                cached = set(
                    Follow.objects.filter(
                        follower__user_id=reader.id
                    ).values_list("following_id", flat=True)
                )
            else:
                cached = set()
            self.context["_followed_profile_ids"] = cached
        return cached

    @property
    def _follower_profile_ids(self):
        """Who follows the reader, read once for the whole response.

        The mirror of `_followed_profile_ids`, cached in the shared context for
        the same reason: asked per profile it would be a query per row, and a
        repost's nested author would ask again on every row.

        Empty for an anonymous reader, who has no followers to be followed by,
        without asking the database at all.
        """
        cached = self.context.get("_follower_profile_ids")
        if cached is None:
            reader = getattr(self.context.get("request"), "user", None)
            if reader and reader.is_authenticated:
                cached = set(
                    Follow.objects.filter(
                        following__user_id=reader.id
                    ).values_list("follower_id", flat=True)
                )
            else:
                cached = set()
            self.context["_follower_profile_ids"] = cached
        return cached

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_profile_photo_url(self, profile):
        return profile_photo_url_for(profile, self.context.get("request"))

    @extend_schema_field(serializers.ListField(child=serializers.CharField()))
    def get_disciplines(self, profile):
        return disciplines_for(profile)

    # Prompts ride along on the profile because they are three short rows
    # that prefetch with it. Highlights do not: each one costs a query
    # into the set history, and a page of gym members would pay it per
    # person. They have their own endpoint, so the cost is asked for.
    @extend_schema_field(ProfilePromptSerializer(many=True))
    def get_prompts(self, profile):
        return ProfilePromptSerializer(profile.prompts.all(), many=True).data

    # Prefetched by the viewset alongside the prompts. Six rows at most, and a
    # profile without them serialises as an empty list rather than as a missing
    # key, so a client never has to tell "none" from "not sent".
    @extend_schema_field(ProfileSocialLinkSerializer(many=True))
    def get_social_links(self, profile):
        return ProfileSocialLinkSerializer(
            profile.social_links.all(), many=True
        ).data

    # `is_body_metrics_public` had nothing reading it: the public profile never
    # carried measurements at all, so the switch the user was offered did
    # nothing. These honour it, and withhold by returning null rather than by
    # dropping the key, so the shape of the response does not change with it.

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_height_cm(self, profile):
        return profile.height_cm if profile.shows_height else None

    def _public_kilograms(self, profile, shown, value):
        if not shown or value is None:
            return None
        return PUBLIC_KILOGRAMS.to_representation(value)

    @extend_schema_field(serializers.DecimalField(
        max_digits=6, decimal_places=2, allow_null=True
    ))
    def get_weight_kg(self, profile):
        return self._public_kilograms(profile, profile.shows_weight, profile.weight_kg)

    @extend_schema_field(serializers.DecimalField(
        max_digits=6, decimal_places=2, allow_null=True
    ))
    def get_target_weight_kg(self, profile):
        return self._public_kilograms(
            profile, profile.shows_target_weight, profile.target_weight_kg
        )


class RepbaseUserSerializer(serializers.ModelSerializer):
    def validate(self, attrs):
        self._confirm_new_email(attrs)
        check_public_content(attrs, request=self.context.get("request"))
        return attrs

    def _confirm_new_email(self, attrs):
        """A different email address needs the account's password as well.

        The email is where a password reset goes. Changing it took only a
        token, so whoever held a stolen one could move the address and reset
        the password -- turning a token that can be revoked into an account
        that cannot be recovered. A wrong password counts against the same
        per-username limit as a failed sign-in, so this is not a way to guess.
        """
        supplied = attrs.pop("current_password", None)
        email = attrs.get("user", {}).get("email")
        user = getattr(self.instance, "user", None)
        if user is None or email is None or email.lower() == (user.email or "").lower():
            return
        limit = FailedSignInLimit(user.username)
        limit.check()
        if not supplied or not user.check_password(supplied):
            if supplied:
                limit.record_failure()
            raise serializers.ValidationError(
                {"current_password": "Enter your current password to change your email address."}
            )

    username = serializers.CharField(source="user.username", max_length=150)
    first_name = serializers.CharField(source="user.first_name", max_length=150)
    last_name = serializers.CharField(source="user.last_name", max_length=150)
    email = serializers.EmailField(source="user.email")
    gym_name = serializers.CharField(
        source="gym.name", read_only=True, allow_null=True, default=None
    )
    gym_city = serializers.CharField(
        source="gym.city", read_only=True, allow_null=True, default=None
    )
    profile_photo_url = serializers.SerializerMethodField()
    #: Whether this account may open the private insights dashboard.
    #:
    #: Answered by the same function the dashboard itself guards with, rather
    #: than by a second copy of the rule. The client had been checking the
    #: admin address by hand, which is one of four conditions -- staff, active,
    #: that address, and an explicit AnalyticsAccess grant -- so it both
    #: offered the link to accounts the server would refuse and hid it from a
    #: future admin on a different address.
    #:
    #: Discoverability only. Django checks `allowed` again on every request to
    #: /insights/, and this field grants nothing.
    can_view_insights = serializers.SerializerMethodField()
    disciplines = DisciplineListField(
        child=serializers.ChoiceField(choices=RepbaseUser.TrainingStyle.choices),
        required=False,
        allow_empty=True,
    )

    #: Declared so blank reaches `validate_time_zone`. Left to the model field,
    #: DRF refuses an empty string before the validator runs, and "put me back
    #: on UTC" becomes an error the client cannot act on.
    time_zone = serializers.CharField(
        max_length=64, required=False, allow_blank=True
    )

    #: Read-only here. They are edited through me/social-links/, which replaces
    #: the set in one request; letting a profile PATCH carry them too would be
    #: two ways to write the same rows and one of them would drift.
    social_links = ProfileSocialLinkSerializer(many=True, read_only=True)

    #: Write-only, and needed only when `email` changes. Bounded like the
    #: password a sign-in accepts.
    current_password = serializers.CharField(
        write_only=True,
        required=False,
        allow_blank=True,
        max_length=4096,
        help_text="The account's password. Required when changing email.",
    )

    class Meta:
        model = RepbaseUser
        fields = [
            "id",
            "username",
            "first_name",
            "last_name",
            "email",
            "birthdate",
            "height_cm",
            "weight_kg",
            "target_weight_kg",
            "daily_step_goal",
            "unit_preference",
            "time_zone",
            "bio",
            "profile_photo_url",
            "disciplines",
            "can_view_insights",
            "gym",
            "gym_name",
            "gym_city",
            "shows_height",
            "shows_weight",
            "shows_target_weight",
            "is_profile_public",
            "social_links",
            "current_password",
            "created_at",
            "updated_at",
        ]
        #: Bounded. Zero would make every day a goal day and the bar
        #: meaningless, and the ceiling stops a typo writing a number
        #: nothing on screen can render.
        extra_kwargs = {
            "daily_step_goal": {"min_value": 1_000, "max_value": 100_000},
        }
        read_only_fields = [
            "id",
            "profile_photo_url",
            "gym_name",
            "can_view_insights",
            "gym_city",
            "social_links",
            "created_at",
            "updated_at",
        ]

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_profile_photo_url(self, profile):
        return profile_photo_url_for(profile, self.context.get("request"))

    @extend_schema_field(serializers.BooleanField())
    def get_can_view_insights(self, profile):
        # Imported here rather than at module scope: analytics reads models,
        # and a top-level import would have serializers and analytics waiting
        # on each other the first time either is loaded.
        from .analytics import allowed

        request = self.context.get("request")
        if request is None or not hasattr(request, "user"):
            return False
        # Only ever about the person asking. A serializer rendering somebody
        # else's profile must not report what that person may open.
        if profile.user_id != getattr(request.user, "id", None):
            return False
        return allowed(request.user)

    def validate_username(self, value):
        # Only a username being changed is held to the rules. The app sends
        # the current one back with every profile save, and an account made
        # before the rules existed must still be able to edit its bio.
        current = getattr(getattr(self.instance, "user", None), "username", None)
        if value != current:
            check_new_username(value)
        queryset = User.objects.filter(username__iexact=value)
        if self.instance:
            queryset = queryset.exclude(pk=self.instance.user_id)
        if queryset.exists():
            raise serializers.ValidationError("This username is already in use.")
        return value

    def _check_changed_name(self, field, value):
        # Like the username: the app resends both names on every save, so
        # only a name being changed is checked.
        current = getattr(getattr(self.instance, "user", None), field, None)
        return value if value == current else check_display_name(value)

    def validate_first_name(self, value):
        return self._check_changed_name("first_name", value)

    def validate_last_name(self, value):
        return self._check_changed_name("last_name", value)

    def validate_email(self, value):
        queryset = User.objects.filter(email__iexact=value)
        if self.instance:
            queryset = queryset.exclude(pk=self.instance.user_id)
        if queryset.exists():
            raise serializers.ValidationError("This email address is already in use.")
        return value.lower()

    def validate_birthdate(self, value):
        # Judged where the user is. A date that is still today in Honolulu is
        # already tomorrow in UTC, and refusing it would be the server telling
        # somebody their birthday has not happened yet.
        if value and value > today_for(self.instance):
            raise serializers.ValidationError("Birthdate cannot be in the future.")
        return value

    def validate_time_zone(self, value):
        name = (value or "").strip()
        if not name:
            return "UTC"
        # Checked against what this machine actually knows, not a list kept
        # here that would drift every time the zone database is updated.
        if name not in available_timezones():
            raise serializers.ValidationError("Not a time zone this server knows.")
        return name

    @transaction.atomic
    def update(self, instance, validated_data):
        user_data = validated_data.pop("user", {})
        # Held aside because disciplines live in their own table, not on the
        # profile row, so the model serializer cannot assign them.
        has_disciplines = "disciplines" in validated_data
        disciplines = validated_data.pop("disciplines", None)
        instance = super().update(instance, validated_data)
        if user_data:
            for field, value in user_data.items():
                setattr(instance.user, field, value)
            instance.user.save(update_fields=list(user_data))
        if has_disciplines:
            replace_disciplines(instance, disciplines or [])
        return instance


#: What a username may be made of: ASCII letters, digits and @ . + - _.
#:
#: Django's own rule for its User model, which this API never applied --
#: `create_user` does not run model validators, and these are plain
#: serializers rather than model ones. So "../admin", a name made of spaces,
#: or one carrying a right-to-left override that renders it backwards were all
#: accepted and printed as somebody's @handle.
#:
#: The ASCII variant rather than the Unicode one because a handle is how one
#: person is told apart from another, and Unicode lets "аdmin" with a Cyrillic
#: "а" sit beside the real one looking identical.
USERNAME_CHARACTERS = ASCIIUsernameValidator()

#: Handles that would read as the service speaking. Compared without regard to
#: case, and only on a new or changed username, so nobody already holding one
#: is touched.
RESERVED_USERNAMES = frozenset({
    "admin", "administrator", "moderator", "mod", "staff", "support", "help",
    "security", "root", "system", "official", "rytivo", "repbase",
})

#: Characters that reorder or hide text without being visible themselves:
#: bidirectional overrides and isolates, a zero-width space, the word joiner
#: and a byte-order mark. In a display name they let "Bob" render as somebody
#: else's name, or two names that look identical differ invisibly.
#:
#: The zero-width joiner and non-joiner are deliberately absent. They are what
#: holds "👩‍💻" together as one emoji, and Persian and several Indic scripts
#: need them to spell ordinary words.
INVISIBLE_FORMATTING = frozenset(
    [chr(code) for code in range(0x202A, 0x202F)]
    + [chr(code) for code in range(0x2066, 0x206A)]
    + ["\u200b", "\u2060", "\ufeff"]
)


def check_new_username(value):
    """Refuse a username nobody should be given. Raises a field error."""
    try:
        USERNAME_CHARACTERS(value)
    except DjangoValidationError:
        raise serializers.ValidationError(
            "Usernames can use letters, numbers and @ . + - _ only."
        )
    if value.lower() in RESERVED_USERNAMES:
        raise serializers.ValidationError("That username is not available.")


def check_display_name(value):
    """Refuse a name carrying characters that disguise what it says."""
    if any(character in INVISIBLE_FORMATTING for character in value):
        raise serializers.ValidationError(
            "Names cannot contain invisible formatting characters."
        )
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise serializers.ValidationError("Names cannot contain control characters.")
    return value


#: Bounds on a password as typed. The floor is Django's validators' business;
#: the ceiling is this API's. Without one, a megabyte "password" is run through
#: UserAttributeSimilarityValidator, which compares it against the username
#: and email with difflib -- quadratic work bought with a single request.
#:
#: Sign-in accepts a longer one than registration does, so that nobody who
#: already has a long password is shut out by a limit introduced after it.
MAX_NEW_PASSWORD_LENGTH = 256
MAX_SIGN_IN_PASSWORD_LENGTH = 4096


class RegisterSerializer(serializers.Serializer):
    agreement_version = serializers.CharField(max_length=100, required=False,
        help_text='Version explicitly accepted using the signup Privacy Policy and agreements control. Omit for legacy clients; omission never records agreement acceptance.')
    username = serializers.CharField(max_length=150)
    email = serializers.EmailField()
    password = serializers.CharField(
        write_only=True, min_length=8, max_length=MAX_NEW_PASSWORD_LENGTH
    )
    first_name = serializers.CharField(max_length=150, validators=[check_display_name])
    last_name = serializers.CharField(max_length=150, validators=[check_display_name])

    def validate_username(self, value):
        check_new_username(value)
        if User.objects.filter(username__iexact=value).exists():
            raise serializers.ValidationError("This username is already in use.")
        return value

    def validate_agreement_version(self, value):
        if value != settings.ACCOUNT_AGREEMENT_VERSION:
            raise serializers.ValidationError('Please review the current Privacy Policy and agreements.')
        return value

    def validate_email(self, value):
        value = value.lower()
        if User.objects.filter(email__iexact=value).exists():
            raise serializers.ValidationError("This email address is already in use.")
        return value

    def validate(self, attrs):
        check_public_content(attrs, request=self.context.get("request"))
        candidate = User(
            username=attrs["username"],
            email=attrs["email"],
            first_name=attrs["first_name"],
            last_name=attrs["last_name"],
        )
        password_validation.validate_password(attrs["password"], candidate)
        return attrs

    @transaction.atomic
    def create(self, validated_data):
        agreement = validated_data.pop('agreement_version', None)
        password = validated_data.pop("password")
        user = User.objects.create_user(password=password, **validated_data)
        if agreement:
            from .models import AccountAgreementAcceptance, ModerationConsent
            AccountAgreementAcceptance.objects.create(user=user, version=agreement)
            ModerationConsent.objects.create(user=user,
                version=settings.MODERATION_ACCOUNT_CONSENT_VERSION, granted=True)
        return RepbaseUser.objects.create(user=user)


class LoginSerializer(serializers.Serializer):
    username = serializers.CharField(max_length=150)
    password = serializers.CharField(
        write_only=True, max_length=MAX_SIGN_IN_PASSWORD_LENGTH
    )

    def validate(self, attrs):
        user = authenticate(
            request=self.context.get("request"),
            username=attrs["username"],
            password=attrs["password"],
        )
        if user is None or not user.is_active:
            raise serializers.ValidationError("Invalid username or password.")
        attrs["user"] = user
        return attrs


class AuthResponseSerializer(serializers.Serializer):
    token = serializers.CharField(read_only=True)
    user = RepbaseUserSerializer(read_only=True)


class ExerciseSerializer(serializers.ModelSerializer):
    #: Null on anything the app shipped with rather than a user made.
    #: Declaring the field by hand drops what the model knows -- the FK is
    #: null=True, but a serializer field defaults to allow_null=False -- so
    #: the contract promised an integer on rows that answer with null, and
    #: the generated client could not decode a seeded gym or exercise.
    created_by = serializers.PrimaryKeyRelatedField(read_only=True, allow_null=True)

    # The library's description of a shared exercise; see Exercise. Read-only
    # because only the library sync writes them, and empty on every custom
    # exercise. Declared rather than inferred so the JSON lists document
    # themselves as lists of strings instead of "any JSON", and so the slug
    # says it can be null.
    slug = serializers.CharField(read_only=True, allow_null=True)
    aliases = serializers.ListField(child=serializers.CharField(), read_only=True)
    category = serializers.CharField(read_only=True)
    equipment = serializers.CharField(read_only=True)
    movement_pattern = serializers.CharField(read_only=True)
    level = serializers.CharField(read_only=True)
    mechanic = serializers.CharField(read_only=True)
    force = serializers.CharField(read_only=True)
    family = serializers.CharField(read_only=True)
    primary_muscles = serializers.ListField(child=serializers.CharField(), read_only=True)
    secondary_muscles = serializers.ListField(child=serializers.CharField(), read_only=True)
    disciplines = serializers.ListField(child=serializers.CharField(), read_only=True)
    instructions = serializers.ListField(child=serializers.CharField(), read_only=True)

    #: Added to a response the app already decodes; see core.schema.
    optional_response_fields = frozenset({
        "slug", "aliases", "category", "equipment", "movement_pattern", "level",
        "mechanic", "force", "family", "primary_muscles", "secondary_muscles",
        "disciplines", "instructions",
    })

    class Meta:
        model = Exercise
        fields = [
            "id",
            "name",
            "muscle_group",
            "created_by",
            "slug",
            "aliases",
            "category",
            "equipment",
            "movement_pattern",
            "level",
            "mechanic",
            "force",
            "family",
            "primary_muscles",
            "secondary_muscles",
            "disciplines",
            "instructions",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "created_by", "created_at", "updated_at"]


class ActivityField(serializers.CharField):
    """An activity slug from `core.activities.ACTIVITIES`.

    A string in the contract, never an enum, so the server can add an
    activity without every app build before it failing to decode the
    response that carries one. The registry is checked here instead.
    """

    def __init__(self, **kwargs):
        kwargs.setdefault("max_length", 40)
        super().__init__(**kwargs)

    def to_internal_value(self, data):
        value = super().to_internal_value(data)
        if value not in ACTIVITIES:
            raise serializers.ValidationError("Not an activity this server knows.")
        return value


def checked_activity_details(activity, details):
    """`clean_activity_details`, with its refusal as a 400 naming each key."""
    try:
        return clean_activity_details(activity, details)
    except ActivityDetailsError as problem:
        raise serializers.ValidationError({"activity_details": problem.errors}) from None


#: What a relation's `target_sets` is when nothing has said otherwise.
DEFAULT_TARGET_SETS = WorkoutExercise._meta.get_field("target_sets").default

SET_TYPES_TOO_LONG = "There are more set types than planned sets."


def fitted_set_types(set_types, target_sets, *, sent):
    """`set_types` made to fit `target_sets`, or a refusal.

    Sent longer than the sets it describes is the client's mistake, said out
    loud: a type for a fourth set of a three-set plan describes nothing, and
    keeping it would make "how many sets" two answers.

    Left longer by a change to `target_sets` alone is trimmed instead. That is
    the case of an app that has never heard of set types -- every build before
    this one -- lowering the set count of a plan a newer app typed. Refusing
    would make an ordinary edit fail on a field its sender cannot see or fix;
    trimming drops exactly the types of the sets that were removed.
    """
    if len(set_types) <= target_sets:
        return set_types
    if sent:
        raise serializers.ValidationError({"set_types": SET_TYPES_TOO_LONG})
    return set_types[:target_sets]


class WorkoutPlannedSetSerializer(serializers.Serializer):
    """One ordered target, not a completed/logged set. Null means unspecified."""
    id = serializers.UUIDField()
    set_type = serializers.ChoiceField(choices=core_models.SetType.choices)
    target_reps = serializers.IntegerField(required=False, allow_null=True, min_value=1, max_value=1000)
    target_weight_kg = serializers.DecimalField(required=False, allow_null=True, max_digits=7,
                                                decimal_places=2, min_value=Decimal("0"))

    def to_internal_value(self, data):
        if isinstance(data, dict):
            # A parent PATCH is partial, but each submitted row is a complete
            # replacement, never a partial row patch keyed by its position.
            missing = {"id", "set_type"} - set(data)
            if missing:
                raise serializers.ValidationError({key: "This field is required." for key in sorted(missing)})
            if set(data) - set(self.fields):
                raise serializers.ValidationError("Unknown planned-set fields.")
            if "id" in data and not isinstance(data["id"], str):
                raise serializers.ValidationError({"id": "Use a UUID string."})
            reps = data.get("target_reps")
            if reps is not None and (isinstance(reps, bool) or not isinstance(reps, int)):
                raise serializers.ValidationError({"target_reps": "Use a whole number or null."})
            weight = data.get("target_weight_kg")
            if weight is not None and not isinstance(weight, str):
                raise serializers.ValidationError({"target_weight_kg": "Use a decimal string or null."})
        result = super().to_internal_value(data)
        # JSONField stores canonical strings, not Decimal/UUID objects.
        result["id"] = str(result["id"])
        result["target_reps"] = result.get("target_reps")
        weight = result.get("target_weight_kg")
        result["target_weight_kg"] = format(weight, ".2f") if weight is not None else None
        return result


def settle_planned_sets(attrs, instance=None):
    """Preserve explicit targets from old clients; rows own count and kinds."""
    current = getattr(instance, "planned_sets", [])
    if "planned_sets" in attrs:
        rows = attrs["planned_sets"]
        ids = [row["id"] for row in rows]
        if len(ids) != len(set(ids)):
            raise serializers.ValidationError({"planned_sets": "Each set needs a distinct UUID."})
        if rows:
            attrs["target_sets"] = len(rows)
            attrs["set_types"] = [row["set_type"] for row in rows]
            # A single old-reader target cannot represent different row targets.
            # Never project one set's number onto every set in older clients.
            attrs["target_reps"] = None
            attrs["target_weight_kg"] = None
    elif current:
        for field in ("target_sets", "set_types", "target_reps", "target_weight_kg", "exercise"):
            if field in attrs and attrs[field] != getattr(instance, field):
                raise serializers.ValidationError({"planned_sets": "This workout has individual set targets. Reload with a supported app before changing its set plan."})
    return attrs


class WorkoutCapabilitiesSerializer(serializers.Serializer):
    planned_sets_version = serializers.IntegerField(read_only=True)


class WorkoutExerciseSerializer(serializers.ModelSerializer):
    exercise_name = serializers.CharField(source="exercise.name", read_only=True)
    planned_sets = WorkoutPlannedSetSerializer(many=True, required=False, max_length=core_models.MAX_PLANNED_SET_TYPES,
        help_text="Ordered explicit targets. Nonempty rows define target_sets and set_types and clear aggregate target_reps/target_weight_kg. Empty uses legacy aggregate targets; omission preserves existing rows.")
    # The three below are declared rather than inferred, for the reason
    # PlannerEntrySerializer.duration_minutes is: the bounds belong in the
    # contract, and left to the model the schema advertised the database's
    # integer range. What each one means is on the model.
    #
    # All three are optional on the way in and on the way out. In, because a
    # client that predates them must still be able to write a plan; out,
    # because a response from a server that predates them does not carry them,
    # and a generated client that required them could not read it.
    rest_seconds = serializers.IntegerField(
        required=False,
        allow_null=True,
        min_value=0,
        max_value=core_models.MAX_REST_SECONDS,
        help_text=(
            "Rest after each set, in seconds. Null uses the person's own "
            "default rest; 0 means no rest timer."
        ),
    )
    superset_group = serializers.IntegerField(
        required=False,
        allow_null=True,
        min_value=1,
        max_value=core_models.MAX_SUPERSET_GROUP,
        help_text=(
            "Exercises of one workout sharing this number are a superset, "
            "performed back to back in their order. Null is not in one."
        ),
    )
    set_types = serializers.ListField(
        child=serializers.ChoiceField(choices=core_models.SetType.choices),
        required=False,
        max_length=core_models.MAX_PLANNED_SET_TYPES,
        help_text=(
            "The type of each planned set, in order. Empty means every set is "
            "normal; sets past the end of the list are normal. Never longer "
            "than target_sets."
        ),
    )

    #: Whether an omitted `target_sets` means the model's default.
    #:
    #: True wherever this serializer writes a relation it alone describes: a
    #: new one, or the one in `self.instance`. A plan item is different -- it
    #: may land on an existing relation found only when the plan is applied,
    #: whose own set count is the one that matters -- so the plan serializer
    #: leaves that case to `WorkoutTemplateSerializer.update`.
    omitted_target_sets_is_default = True

    class Meta:
        model = WorkoutExercise
        fields = [
            "id",
            "workout",
            "exercise",
            "exercise_name",
            "order",
            "target_sets",
            "target_reps",
            "target_weight_kg",
            "notes",
            "rest_seconds",
            "superset_group",
            "set_types",
            "planned_sets",
        ]
        read_only_fields = ["id", "exercise_name"]

    def validate(self, attrs):
        profile = self.context["request"].user.repbase_profile
        workout = attrs.get("workout", getattr(self.instance, "workout", None))
        exercise = attrs.get("exercise", getattr(self.instance, "exercise", None))
        if workout and workout.owner_id != profile.id:
            raise serializers.ValidationError("Workout does not belong to this user.")
        if exercise and exercise.created_by_id not in (None, profile.id):
            raise serializers.ValidationError("Exercise is not available to this user.")

        attrs = settle_planned_sets(attrs, self.instance)

        target_sets = attrs.get("target_sets", getattr(self.instance, "target_sets", None))
        if target_sets is None and self.omitted_target_sets_is_default:
            target_sets = DEFAULT_TARGET_SETS
        if target_sets is not None:
            sent = "set_types" in attrs
            current = attrs.get("set_types", getattr(self.instance, "set_types", []))
            fitted = fitted_set_types(current, target_sets, sent=sent)
            if sent or fitted != current:
                attrs["set_types"] = fitted
        return attrs

    @transaction.atomic
    def create(self, validated_data):
        # Same parent lock as template replacements and session snapshots.
        get_object_or_404(WorkoutTemplate.objects.select_for_update(), pk=validated_data["workout"].pk)
        return super().create(validated_data)

    @transaction.atomic
    def update(self, instance, validated_data):
        if "workout" in validated_data and validated_data["workout"].pk != instance.workout_id:
            raise serializers.ValidationError({"workout": "An exercise relation cannot move to another workout."})
        get_object_or_404(WorkoutTemplate.objects.select_for_update(), pk=instance.workout_id)
        instance = get_object_or_404(WorkoutExercise.objects.select_for_update(), pk=instance.pk)
        settle_planned_sets(validated_data, instance)
        target_sets = validated_data.get("target_sets", instance.target_sets)
        current = validated_data.get("set_types", instance.set_types)
        fitted = fitted_set_types(current, target_sets, sent="set_types" in validated_data)
        if fitted != current:
            validated_data["set_types"] = fitted
        return super().update(instance, validated_data)


class InitialWorkoutExerciseSerializer(WorkoutExerciseSerializer):
    class Meta(WorkoutExerciseSerializer.Meta):
        fields = [
            "exercise",
            "order",
            "target_sets",
            "target_reps",
            "target_weight_kg",
            "notes",
            "rest_seconds",
            "superset_group",
            "set_types",
            "planned_sets",
        ]
        read_only_fields = []


class WorkoutPlanExerciseSerializer(InitialWorkoutExerciseSerializer):
    relation_id = serializers.IntegerField(required=False, min_value=1)
    order = serializers.IntegerField(min_value=1, max_value=10000)

    # See the note on the base class. Checked here when the item carries its
    # own set count, and against the relation it lands on otherwise.
    omitted_target_sets_is_default = False

    class Meta(InitialWorkoutExerciseSerializer.Meta):
        fields = ["relation_id", *InitialWorkoutExerciseSerializer.Meta.fields]


class WorkoutTemplateSerializer(serializers.ModelSerializer):
    supports_planned_sets = serializers.SerializerMethodField()
    planned_sets_version = serializers.IntegerField(required=False, write_only=True, min_value=1, max_value=1,
        help_text="Send 1 after checking workouts/capabilities/ when intentionally replacing/removing explicit per-set exercise plans.")
    exercise_plan = WorkoutPlanExerciseSerializer(
        many=True, required=False, write_only=True, max_length=200,
        help_text="Update-only: atomically replace the exercise plan, preserving supplied relation IDs.",
    )
    initial_exercises = InitialWorkoutExerciseSerializer(
        many=True, required=False, write_only=True, max_length=200,
        help_text="Create-only: save all initial exercises in the same transaction as the template.",
    )
    initial_date = serializers.DateField(
        required=False, write_only=True,
        help_text="Create-only: optionally schedule the new template in the same transaction.",
    )
    owner = serializers.PrimaryKeyRelatedField(read_only=True)
    # Declared explicitly so the field is "a machine or nothing" rather than
    # also accepting an empty string, which would put a third, meaningless
    # case in every generated client.
    cardio_machine = serializers.ChoiceField(
        choices=CardioMachine.choices,
        required=False,
        allow_null=True,
    )
    exercises = WorkoutExerciseSerializer(
        source="workout_exercises",
        many=True,
        read_only=True,
    )
    #: When this workout was last actually trained. See `get_last_performed_at`.
    last_performed_at = serializers.SerializerMethodField()
    #: What the workout is, beside the legacy `workout_type`. A plain string
    #: rather than a ChoiceField: a ChoiceField is an enum in the contract,
    #: and an enum in a response cannot grow without breaking the generated
    #: Swift client. Checked against the registry in `validate_activity`.
    activity = ActivityField(
        required=False,
        help_text=(
            "What the workout is: a slug from the server's activity list "
            "(weightlifting, running, tennis, yoga, ...). Setting it also sets "
            "workout_type to the activity's family. Always present in "
            "responses; treat a slug you do not know as `other`."
        ),
    )

    #: Added to a response the app already decodes; see core.schema.
    optional_response_fields = frozenset({"last_performed_at", "activity", "supports_planned_sets"})

    class Meta:
        model = WorkoutTemplate
        fields = [
            "id",
            "owner",
            "name",
            "workout_type",
            "activity",
            "cardio_machine",
            "cardio_target_minutes",
            "description",
            "exercises",
            "initial_exercises",
            "initial_date",
            "exercise_plan",
            "last_performed_at",
            "created_at",
            "updated_at",
            "supports_planned_sets",
            "planned_sets_version",
        ]
        read_only_fields = ["id", "owner", "created_at", "updated_at"]

    @extend_schema_field(serializers.BooleanField())
    def get_supports_planned_sets(self, workout):
        return True

    @extend_schema_field(serializers.DateTimeField(allow_null=True))
    def get_last_performed_at(self, workout):
        """When this workout was last trained, or null if it never has been.

        "Trained" is `performed_sessions`: a finished session of this workout
        that recorded at least one set, timed by when it ended. A session
        finished without logging anything is not the workout having been done,
        and a saved-workouts list that said "yesterday" over one would be
        telling somebody they trained when they did not.

        Read from the annotation `WorkoutTemplateViewSet` puts on every row,
        so a page of workouts costs no extra queries; a workout that arrives
        without it -- the one a create or an update just wrote -- asks once.
        """
        if hasattr(workout, "last_performed_annotation"):
            performed = workout.last_performed_annotation
        else:
            performed = (
                core_models.performed_sessions()
                .filter(workout=workout, repbase_user_id=workout.owner_id)
                .values_list("performed_at", flat=True)
                .first()
            )
        if performed is None:
            return None
        return serializers.DateTimeField().to_representation(performed)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        # Always an activity, including for a row some path wrote around
        # `save()` (a queryset update, a bulk create).
        if "activity" in data:
            data["activity"] = instance.activity_or_default
        return data

    def validate(self, attrs):
        attrs = self._settle_activity(attrs)
        if not self.instance and "exercise_plan" in attrs:
            raise serializers.ValidationError("Use initial_exercises when creating a workout.")
        if self.instance and ("initial_exercises" in attrs or "initial_date" in attrs):
            raise serializers.ValidationError("Initial exercises and date are only accepted for a new workout.")
        orders = [entry.get("order", 1) for entry in attrs.get("initial_exercises", [])]
        if len(orders) != len(set(orders)):
            raise serializers.ValidationError({"initial_exercises": "Each exercise needs a distinct order."})
        plan = attrs.get("exercise_plan", [])
        plan_orders = [entry["order"] for entry in plan]
        relations = [entry["relation_id"] for entry in plan if "relation_id" in entry]
        if len(plan_orders) != len(set(plan_orders)) or len(relations) != len(set(relations)):
            raise serializers.ValidationError({"exercise_plan": "Orders and relation IDs must be unique."})
        return attrs

    @transaction.atomic
    def update(self, instance, validated_data):
        instance = get_object_or_404(WorkoutTemplate.objects.select_for_update(), pk=instance.pk)
        planned_sets_version = validated_data.pop("planned_sets_version", None)
        plan = validated_data.pop("exercise_plan", None)
        if plan is not None:
            rows = list(instance.workout_exercises.all())
            by_id = {row.pk: row for row in rows}
            if any(entry.get("relation_id") not in by_id for entry in plan if "relation_id" in entry):
                raise serializers.ValidationError({"exercise_plan": "An exercise relation is not in this workout. Reload the plan."})
            # Move existing rows aside first so exchanging positions never
            # violates the unique(workout, order) constraint halfway through.
            taken = {row.order for row in rows} | {entry["order"] for entry in plan}
            spare = (number for number in itertools.count(1) if number not in taken)
            original = {(row.order, row.exercise_id): row for row in rows}
            for row in rows:
                # Bounded spare positions, not max(order)+1, which can overflow
                # PostgreSQL's integer column for an older sparse plan.
                row.order = next(spare)
                row.save(update_fields=["order"])
            kept = set()
            reserved = {entry["relation_id"] for entry in plan if "relation_id" in entry}
            for entry in plan:
                values = dict(entry)
                relation_id = values.pop("relation_id", None)
                row = by_id.get(relation_id) if relation_id else original.get((values["order"], values["exercise"].pk))
                if not relation_id and row is not None and row.pk in reserved:
                    row = None
                # Only what the item says is written, so a field it leaves out
                # keeps the relation's current value -- rest, superset and set
                # types included, the same as target_reps and notes always
                # have. That is what lets an app that has never heard of the
                # new fields edit a plan without wiping them. A new relation
                # gets the model's defaults for whatever is left out.
                #
                # Set types are checked against the set count here rather
                # than in the item serializer when the item leaves the count
                # out, because only now is it known which relation's count
                # that is.
                existing = row is not None and row.pk not in kept
                settle_planned_sets(values, row if existing else None)
                target_sets = values.get(
                    "target_sets", row.target_sets if existing else DEFAULT_TARGET_SETS
                )
                set_types = values.get("set_types", row.set_types if existing else [])
                try:
                    fitted = fitted_set_types(set_types, target_sets, sent="set_types" in values)
                except serializers.ValidationError:
                    raise serializers.ValidationError(
                        {"exercise_plan": SET_TYPES_TOO_LONG}
                    ) from None
                if fitted != set_types:
                    values["set_types"] = fitted
                if existing:
                    for field, value in values.items():
                        setattr(row, field, value)
                    row.save()
                else:
                    row = WorkoutExercise.objects.create(workout=instance, **values)
                kept.add(row.pk)
            removed = [row for row in rows if row.pk not in kept]
            if planned_sets_version != 1 and any(row.planned_sets for row in removed):
                raise serializers.ValidationError({"planned_sets_version": "Reload with a supported app before replacing individual set targets."})
            instance.workout_exercises.exclude(pk__in=kept).delete()
        return super().update(instance, validated_data)

    @transaction.atomic
    def create(self, validated_data):
        validated_data.pop("planned_sets_version", None)
        exercises = validated_data.pop("initial_exercises", [])
        date = validated_data.pop("initial_date", None)
        workout = super().create(validated_data)
        for entry in exercises:
            WorkoutExercise.objects.create(workout=workout, **entry)
        if date is not None:
            WorkoutSchedule.objects.create(owner=workout.owner, workout=workout, scheduled_date=date)
        return workout

    def validate_name(self, value):
        """Report a duplicate name as a validation error, not a crash.

        Workout names are unique per owner, but `owner` is read-only and set
        during creation, so the generated validators cannot see it. Without
        this the database constraint surfaces as an unhandled 500.
        """
        request = self.context.get("request")
        if request is None:
            return value

        owner = request.user.repbase_profile
        duplicates = WorkoutTemplate.objects.filter(owner=owner, name=value)
        if self.instance is not None:
            duplicates = duplicates.exclude(pk=self.instance.pk)
        if duplicates.exists():
            raise serializers.ValidationError(
                "You already have a workout with this name."
            )
        return value

    def _settle_activity(self, attrs):
        """Keep `activity` and `workout_type` saying the same thing.

        Two generations of app write workouts. A new one sends the activity,
        and the family follows from it -- whatever `workout_type` it may also
        have sent, since the activity is the more specific of the two.

        An old one knows only `workout_type`, and sends it on every edit. Read
        alone it means that family's default activity, except when the workout
        is already an activity *of* that family: an old build renaming a
        tennis workout sends `lifting`, tennis's own family, and turning the
        workout into weightlifting would be the server losing what the person
        chose on another device.

        A new workout that says neither is lifting, as it always was.
        """
        if "activity" in attrs:
            attrs["workout_type"] = ACTIVITIES[attrs["activity"]].family
            return attrs
        if "workout_type" in attrs:
            family = attrs["workout_type"]
            current = ACTIVITIES.get(self.instance.activity) if self.instance else None
            if current is None or current.family != family:
                attrs["activity"] = LEGACY_DEFAULT_ACTIVITY[family]
            return attrs
        if self.instance is None:
            attrs["workout_type"] = WorkoutTemplate.WorkoutType.LIFTING
            attrs["activity"] = DEFAULT_ACTIVITY
        return attrs


class WorkoutScheduleSerializer(serializers.ModelSerializer):
    owner = serializers.PrimaryKeyRelatedField(read_only=True)
    workout_name = serializers.CharField(source="workout.name", read_only=True)

    class Meta:
        model = WorkoutSchedule
        fields = [
            "id",
            "owner",
            "workout",
            "workout_name",
            "scheduled_date",
            "notes",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "owner", "workout_name", "created_at", "updated_at"]

    def validate_workout(self, value):
        if value.owner_id != self.context["request"].user.repbase_profile.id:
            raise serializers.ValidationError("Workout does not belong to this user.")
        return value

    def create(self, validated_data):
        # The app may retry a date assignment after losing its response.
        # Reuse the unique row without changing notes, rotation or repeat
        # ownership. Never silently discard a conflicting notes edit.
        notes = validated_data.pop("notes", "")
        row, created = WorkoutSchedule.objects.get_or_create(
            **validated_data, defaults={"notes": notes}
        )
        if not created and notes and notes != row.notes:
            raise serializers.ValidationError({"notes": "Edit the existing schedule to change its notes."})
        return row


class PlannerSyncSerializer(serializers.Serializer):
    """The range of scheduled days to give planner tasks to.

    Named without the Request suffix: a serializer called
    PlannerSyncRequestSerializer generates PlannerSyncRequestRequest.
    """

    start = serializers.DateField()
    end = serializers.DateField()

    def validate(self, attrs):
        if attrs["end"] < attrs["start"]:
            raise serializers.ValidationError(
                {"end": "The end of the range is before its start."}
            )
        return attrs


class PlannerSubtaskSerializer(serializers.ModelSerializer):
    """One step of a task, as it appears nested under its parent.

    Deliberately not the full serializer. Subtasks are one level deep, so a
    step has no steps of its own, and nesting the full thing would advertise
    a `subtasks` array that is always empty and invite a client to recurse
    into it. The fields here are what a checklist row draws.
    """

    is_complete = serializers.BooleanField(read_only=True)

    class Meta:
        model = PlannerEntry
        fields = ["id", "title", "is_complete", "completed_at", "notes"]
        read_only_fields = fields


class PlannerEntrySerializer(serializers.ModelSerializer):
    """A task or event on the planner.

    ``is_complete`` is what the client writes; ``completed_at`` is the record
    of when it happened and is read-only. Keeping both means ticking a task off
    does not throw away the time it was done.
    """

    owner = serializers.PrimaryKeyRelatedField(read_only=True)
    recurrence_id = serializers.IntegerField(read_only=True, allow_null=True)
    scheduling_timezone = serializers.CharField(required=False, allow_blank=True, max_length=64)
    optional_response_fields = frozenset({"recurrence_id", "color", "scheduling_timezone"})
    # Explicitly nullable: most entries have no workout, and without this the
    # schema promises a string where the API sends null, which makes every
    # ordinary task fail to decode in a generated client.
    workout_name = serializers.CharField(
        source="workout.name", read_only=True, allow_null=True, default=None
    )
    is_complete = serializers.BooleanField(required=False)
    # Declared rather than inferred: left to the model field, the schema
    # advertised 0 to 2**63 and a generated client would happily send a
    # number the server refuses. The bounds belong in the contract.
    duration_minutes = serializers.IntegerField(
        required=False,
        allow_null=True,
        min_value=MIN_PLANNER_DURATION_MINUTES,
        max_value=MAX_PLANNER_DURATION_MINUTES,
    )
    #: The steps of this task, in the day's own order. Empty on a task that
    #: has none, and always empty on a step, which cannot have its own.
    subtasks = PlannerSubtaskSerializer(many=True, read_only=True)
    #: So a client can draw "2 of 5" without counting the array itself, and
    #: without the array being the only way to know a task is a heading.
    subtask_count = serializers.SerializerMethodField()
    completed_subtask_count = serializers.SerializerMethodField()
    #: Create-only: make this task repeat. 1 is every day, 2 every other day.
    #: Absent means it happens once, which is what most tasks are.
    repeat_every_days = serializers.IntegerField(
        required=False, write_only=True, min_value=1, max_value=365
    )
    repeat_on_weekdays = serializers.ListField(
        child=serializers.IntegerField(min_value=0, max_value=6),
        min_length=1, max_length=7, required=False, write_only=True,
        help_text="Repeat weekly on selected days: Monday=0 through Sunday=6. Exclusive with repeat_every_days. The first task is on or after scheduled_date.",
    )
    repeat_weekdays = serializers.SerializerMethodField()

    @extend_schema_field(serializers.ListField(child=serializers.IntegerField(min_value=0, max_value=6)))
    def get_repeat_weekdays(self, entry):
        return entry.recurrence.weekdays if entry.recurrence_id else []

    def validate_repeat_on_weekdays(self, value):
        return sorted(set(value))
    #: The first day the repeat no longer applies. Absent or null means it
    #: runs until it is stopped, which is the ordinary case for a habit.
    repeat_ends_on = serializers.DateField(
        required=False, write_only=True, allow_null=True
    )
    #: How often this task repeats, or null when it does not. Read from the
    #: rule rather than stored on the row, so ending a repeat does not have to
    #: rewrite every day it already wrote.
    repeat_interval_days = serializers.SerializerMethodField()

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_repeat_interval_days(self, entry):
        return entry.recurrence.interval_days if entry.recurrence_id and not entry.recurrence.weekdays else None

    @extend_schema_field(serializers.IntegerField())
    def get_subtask_count(self, entry):
        return len(entry.subtasks.all())

    @extend_schema_field(serializers.IntegerField())
    def get_completed_subtask_count(self, entry):
        return sum(1 for step in entry.subtasks.all() if step.completed_at is not None)

    class Meta:
        model = PlannerEntry
        fields = [
            "id",
            "owner",
            "kind",
            "title",
            "category",
            "priority",
            "scheduled_date",
            "scheduled_time",
            "color",
            "scheduling_timezone",
            "recurrence_id",
            "duration_minutes",
            "is_complete",
            "completed_at",
            "workout",
            "workout_name",
            "notes",
            "parent",
            "subtasks",
            "subtask_count",
            "completed_subtask_count",
            "repeat_every_days",
            "repeat_on_weekdays",
            "repeat_weekdays",
            "repeat_ends_on",
            "repeat_interval_days",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "owner",
            "recurrence_id",
            "completed_at",
            "workout_name",
            "subtasks",
            "subtask_count",
            "completed_subtask_count",
            "repeat_interval_days",
            "created_at",
            "updated_at",
        ]

    #: Cleared when a full update leaves them out.
    #:
    #: PUT replaces, and DRF's default is to leave an absent optional field
    #: alone -- which makes PUT behave exactly like PATCH and leaves a client
    #: with no way to take anything back off. That matters here because the
    #: generated iOS client omits a nil rather than sending null, so "no time"
    #: and "don't touch the time" look identical on the wire. Naming these two
    #: is what lets a start time, or a length, be removed once it is set.
    SCHEDULE_FIELDS_CLEARED_BY_PUT = ("scheduled_time", "duration_minutes")

    def _resulting(self, attrs, field):
        """What ``field`` will hold once this request has been applied.

        A rule about a pair of fields has to be judged on what the row becomes,
        and absence means different things depending on the verb: on a PATCH it
        means "leave it", on a PUT it means "clear it".
        """
        if field in attrs:
            return attrs[field]
        if self.instance is None:
            return None
        if self.partial or field not in self.SCHEDULE_FIELDS_CLEARED_BY_PUT:
            return getattr(self.instance, field)
        return None

    def validate_title(self, value):
        title = value.strip()
        if not title:
            raise serializers.ValidationError("Give the task a name.")
        return title

    def validate_scheduling_timezone(self, value):
        name = value.strip()
        if name and name not in available_timezones():
            raise serializers.ValidationError("Use an IANA time zone this server knows.")
        return name

    def validate_workout(self, value):
        if value is None:
            return value
        if value.owner_id != self.context["request"].user.repbase_profile.id:
            raise serializers.ValidationError("Workout does not belong to this user.")
        return value

    def validate_parent(self, value):
        if value is None:
            return value
        if value.owner_id != self.context["request"].user.repbase_profile.id:
            raise serializers.ValidationError("That task belongs to someone else.")
        # One level. A step of a step is refused here so the client is told
        # which field was wrong; the database constraint behind it is what
        # makes the rule true regardless of who is writing.
        if value.is_subtask:
            raise serializers.ValidationError(
                "That is already a step of another task. Steps do not nest."
            )
        if value.kind != PlannerEntry.Kind.TASK:
            raise serializers.ValidationError("An event cannot have steps.")
        if self.instance is not None and value.pk == self.instance.pk:
            raise serializers.ValidationError("A task cannot be a step of itself.")
        # Re-parenting a task that already has steps would make them three
        # deep the moment it moved.
        if self.instance is not None and self.instance.subtasks.exists():
            raise serializers.ValidationError(
                "This task has steps of its own, so it cannot become a step."
            )
        return value

    def validate(self, attrs):
        # A length needs a start. Checked against what the row will end up as
        # rather than only what this request carries, so clearing the time on
        # something an hour long is refused too -- otherwise a PATCH could
        # leave the pair in the state the database constraint forbids, and the
        # refusal would arrive as a 500 instead of a named field error.
        duration = self._resulting(attrs, "duration_minutes")
        start_time = self._resulting(attrs, "scheduled_time")
        # The range is the field's own business. What is left here is the
        # part no single field can see: a length is only meaningful next to a
        # start, and either half can arrive in a different request.
        if duration is not None and start_time is None:
            raise serializers.ValidationError(
                {"duration_minutes": "Give it a start time before a length."}
            )

        # An event happens at a time; it is not something to tick off. Letting
        # one be "completed" would put a checkbox on a birthday.
        kind = attrs.get("kind", getattr(self.instance, "kind", PlannerEntry.Kind.TASK))
        if kind == PlannerEntry.Kind.EVENT and (
            attrs.get("is_complete")
            or (
                self.instance is not None and self.instance.completed_at is not None
                and attrs.get("is_complete") is not False
            )
        ):
            raise serializers.ValidationError(
                {"is_complete": "An event happens rather than being completed."}
            )
        if kind == PlannerEntry.Kind.EVENT and self.instance is not None and self.instance.subtasks.exists():
            raise serializers.ValidationError({"kind": "An event cannot have steps."})

        # A task with steps does not own its own checkbox: the steps are the
        # record of the work and the heading is derived from them. The same
        # shape as the workout rule above, and for the same reason -- the half
        # carrying no evidence is the half that gives.
        if (
            self.instance is not None
            and "is_complete" in attrs
            and self.instance.subtasks.exists()
        ):
            raise serializers.ValidationError(
                {
                    "is_complete": (
                        "This task is done when its steps are. Tick the steps "
                        "off instead."
                    )
                }
            )

        # A step belongs to its parent's day. Left free, a checklist could
        # scatter itself across the week and the heading would sit on a day
        # holding none of its own work.
        parent = attrs.get("parent", getattr(self.instance, "parent", None))
        if parent is not None:
            if kind == PlannerEntry.Kind.EVENT:
                raise serializers.ValidationError({"parent": "An event cannot be a step."})
            if self.instance is not None and self.instance.recurrence_id:
                raise serializers.ValidationError({"parent": "A repeating entry must stand on its own."})
            attrs["scheduled_date"] = parent.scheduled_date
            attrs["kind"] = PlannerEntry.Kind.TASK

        # The narrower default edits this occurrence. Changing the repeat is
        # only permitted with an explicit following scope on its owner route;
        # a read-only recurrence ID can never assign another person's rule.
        request = self.context.get("request")
        scope = request.query_params.get("scope", "occurrence") if request else "occurrence"
        if scope not in ("occurrence", "following"):
            raise serializers.ValidationError({"scope": "Use occurrence or following."})
        following = self.instance is not None and scope == "following"
        if following and (self.instance.recurrence_id is None or self.instance.parent_id is not None):
            raise serializers.ValidationError({"scope": "Following requires a repeating top-level entry."})
        if following and (attrs.get("is_complete") is True or self.instance.completed_at is not None):
            raise serializers.ValidationError({"is_complete": "Complete one occurrence, not a series."})
        interval = attrs.get("repeat_every_days")
        weekdays = attrs.get("repeat_on_weekdays")
        if interval is not None and weekdays is not None:
            raise serializers.ValidationError({"repeat_on_weekdays": "Choose weekdays or an interval, not both."})
        repeat_fields = ("repeat_every_days", "repeat_on_weekdays", "repeat_ends_on")
        if self.instance is not None and any(key in attrs for key in repeat_fields) and not following:
            raise serializers.ValidationError({"repeat_on_weekdays": "Use scope=following to change the repeat's schedule."})
        if interval is not None or weekdays is not None or following:
            if parent is not None:
                raise serializers.ValidationError(
                    {"repeat_every_days": "A step repeats with its task, not on its own."}
                )
            rule = self.instance.recurrence if following else None
            effective_weekdays = weekdays if weekdays is not None else (
                rule.weekdays if rule is not None and interval is None else []
            )
            ends = attrs.get("repeat_ends_on", rule.ends_on if rule else None)
            original_date = (self.instance.recurrence_date or self.instance.scheduled_date) if following else None
            source_date = original_date - timedelta(days=rule.identity_offset_days) if rule else None
            start = attrs.get("scheduled_date", source_date)
            repeater = getattr(self.instance, "owner", None) or self.context["request"].user.repbase_profile
            if following and start is not None and start < today_for(repeater):
                raise serializers.ValidationError({"scheduled_date": "Following edits cannot move a series into the past."})
            if start is not None and start > plan_ahead_limit(repeater):
                raise serializers.ValidationError({"repeat_every_days": "A repeat can start at most a year from today."})
            if effective_weekdays and start is not None and (
                self.instance is None or "scheduled_date" in attrs or weekdays is not None
            ):
                start += timedelta(days=min((weekday - start.weekday()) % 7 for weekday in effective_weekdays))
                attrs["scheduled_date"] = start
            if self.instance is None and start is not None and start < today_for(repeater) - timedelta(days=30):
                raise serializers.ValidationError({"scheduled_date": "A new repeat can start at most 30 days before today."})
            if ends is not None and start is not None and ends <= start:
                raise serializers.ValidationError(
                    {"repeat_ends_on": "The repeat has to end after the day it starts."}
                )
            repeater = getattr(self.instance, "owner", None) or (
                self.context["request"].user.repbase_profile
            )
            # Its first days are written straight away, from the day it starts;
            # see PLAN_AHEAD_LIMIT_DAYS for why that has to be near.
            if start is not None and start > plan_ahead_limit(repeater):
                raise serializers.ValidationError(
                    {"repeat_every_days": "A repeat can start at most a year from today."}
                )
            if self.instance is None:
                running = PlannerRecurrence.objects.filter(owner=repeater).filter(
                    Q(ends_on__isnull=True) | Q(ends_on__gt=today_for(repeater))
                ).exclude(ends_on__lte=F("starts_on"))
                if running.values("series_id").distinct().count() >= core_models.MAX_ACTIVE_PLANNER_REPEATS:
                    raise serializers.ValidationError(
                        {
                            "repeat_every_days": (
                                "You have as many repeating entries as one account can "
                                "hold. End one before adding another."
                            )
                        }
                    )
        elif attrs.get("repeat_ends_on") is not None:
            raise serializers.ValidationError(
                {"repeat_ends_on": "Say how often it repeats before saying when it stops."}
            )

        if start_time is not None:
            # scheduled_time is a floating local wall time, made stable by
            # persisting its zone. Legacy clients may omit this new field.
            zone = attrs.get("scheduling_timezone", getattr(self.instance, "scheduling_timezone", ""))
            if not zone:
                profile = getattr(self.instance, "owner", None) or self.context["request"].user.repbase_profile
                profile_zone = profile.time_zone
                attrs["scheduling_timezone"] = profile_zone if profile_zone in available_timezones() else "UTC"

        # A workout that was trained cannot be un-trained by a checkbox.
        #
        # The session is the record of the training; the tick is only the
        # plan's account of it. While they were allowed to differ, Training
        # showed a finished session with its sets and volume while Home said
        # "up next" and offered Start, and the calendar counted the day as
        # outstanding -- the app telling somebody to do a workout they had
        # just done. The tick is the one that has to give, because it is the
        # one carrying no evidence.
        #
        # Undo remains the way out: it deletes the session, and deleting the
        # session unticks the task (see `WorkoutSessionViewSet.perform_destroy`).
        # That is a different act from clearing a checkbox, and it says so.
        if (
            self.instance is not None
            and attrs.get("is_complete") is False
            and kind == PlannerEntry.Kind.TASK
            and completed_sessions_for(self.instance)
        ):
            raise serializers.ValidationError(
                {
                    "is_complete": (
                        "This workout has a recorded session, so it stays "
                        "done. Use Undo in Training to remove the session."
                    )
                }
            )

        # Tasks and events draw from different halves of the category list.
        # Checked on whatever the row will end up as, not only on what this
        # request happens to carry, so switching a task to an event cannot
        # leave "habit" behind on it.
        category = attrs.get("category", getattr(self.instance, "category", None))
        if kind is not None and category is not None:
            allowed = (
                EVENT_CATEGORIES
                if kind == PlannerEntry.Kind.EVENT
                else TASK_CATEGORIES
            )
            if category not in allowed:
                raise serializers.ValidationError(
                    {
                        "category": (
                            f"'{category}' is not a category "
                            f"{'an event' if kind == PlannerEntry.Kind.EVENT else 'a task'} can have."
                        )
                    }
                )

        # The database refuses a second task for the same workout on the same
        # day. Caught here so it comes back as a validation error naming the
        # field, rather than as the IntegrityError escaping to a 500 -- which
        # is exactly what a duplicate workout name used to do.
        workout = attrs.get("workout", getattr(self.instance, "workout", None))
        date = attrs.get(
            "scheduled_date", getattr(self.instance, "scheduled_date", None)
        )
        # The idiom used elsewhere in this file. profile_for lives in views,
        # and importing it here would make serializers and views import each
        # other.
        owner = getattr(self.instance, "owner", None) or (
            self.context["request"].user.repbase_profile
        )
        if kind == PlannerEntry.Kind.TASK and workout is not None and date is not None:
            clash = PlannerEntry.objects.filter(
                owner=owner,
                workout=workout,
                scheduled_date=date,
                kind=PlannerEntry.Kind.TASK,
            )
            if self.instance is not None:
                clash = clash.exclude(pk=self.instance.pk)
            if clash.exists():
                raise serializers.ValidationError(
                    {
                        "workout": (
                            "That workout is already on the planner for "
                            f"{date}."
                        )
                    }
                )
        return attrs

    def _apply_completion(self, instance, is_complete):
        if is_complete and instance.completed_at is None:
            instance.completed_at = timezone.now()
        elif not is_complete:
            instance.completed_at = None

    def create(self, validated_data):
        is_complete = validated_data.pop("is_complete", False)
        instance = PlannerEntry(**validated_data)
        self._apply_completion(instance, is_complete)
        instance.save()
        return instance

    def update(self, instance, validated_data):
        # PUT replaces: anything the client left out is gone, not merely
        # unmentioned. Only the schedule pair, because those are the two a
        # client has no other way to clear.
        if not self.partial:
            for field in self.SCHEDULE_FIELDS_CLEARED_BY_PUT:
                validated_data.setdefault(field, None)
        has_completion = "is_complete" in validated_data
        is_complete = validated_data.pop("is_complete", False)
        for field, value in validated_data.items():
            setattr(instance, field, value)
        if has_completion:
            self._apply_completion(instance, is_complete)
        instance.save()
        return instance


class WorkoutRecurrenceSerializer(serializers.ModelSerializer):
    """A workout repeating weekly.

    ``effective_from`` and ``effective_until`` are read-only on purpose. The
    server always opens a rule at the current week and closes it at the current
    week, which is what stops a plan reaching backwards into weeks that have
    already been trained.
    """

    owner = serializers.PrimaryKeyRelatedField(read_only=True)
    workout_name = serializers.CharField(source="workout.name", read_only=True)

    class Meta:
        model = WorkoutRecurrence
        fields = [
            "id",
            "owner",
            "workout",
            "workout_name",
            "weekday",
            "effective_from",
            "effective_until",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "owner",
            "workout_name",
            "effective_from",
            "effective_until",
            "created_at",
            "updated_at",
        ]

    def validate_workout(self, value):
        if value.owner_id != self.context["request"].user.repbase_profile.id:
            raise serializers.ValidationError("Workout does not belong to this user.")
        return value

    def validate(self, attrs):
        # Checked here so a repeat the user already has comes back as a 400
        # rather than the partial unique constraint raising a 500.
        workout = attrs.get("workout")
        weekday = attrs.get("weekday")
        if workout is not None and weekday is not None:
            clash = WorkoutRecurrence.objects.filter(
                workout=workout,
                weekday=weekday,
                effective_until__isnull=True,
            )
            if clash.exists():
                raise serializers.ValidationError(
                    "This workout already repeats on that day."
                )
        return attrs


class PlanWeekSerializer(serializers.Serializer):
    """Which week to fill in from the user's weekly repeats."""

    start = serializers.DateField(
        help_text="Any date in the week. The week's Monday is used."
    )


class SessionCardioSerializer(serializers.Serializer):
    """A cardio finisher performed after a session's exercises."""

    machine = serializers.ChoiceField(choices=CardioMachine.choices)
    #: A week. Declared by hand, so nothing else bounds it, and a number past
    #: the database's integer range was a 500 rather than a 400.
    seconds = serializers.IntegerField(min_value=1, max_value=7 * 24 * 60 * 60)
    distance_km = serializers.DecimalField(
        max_digits=7,
        decimal_places=3,
        required=False,
        allow_null=True,
        min_value=0,
    )


class PersonalRecordSerializer(serializers.Serializer):
    """A best set during a session that beat everything logged before it."""

    exercise = serializers.IntegerField(read_only=True)
    exercise_name = serializers.CharField(read_only=True)
    kind = serializers.ChoiceField(
        choices=["heaviest_weight", "best_estimated_1rm"],
        read_only=True,
    )
    value = serializers.FloatField(read_only=True)
    #: Null when this is the first time the exercise has been logged.
    previous_value = serializers.FloatField(read_only=True, allow_null=True)
    reps = serializers.IntegerField(read_only=True, allow_null=True)


class SessionSplitSerializer(serializers.Serializer):
    """Time taken for one kilometer of a session.

    The final entry may cover less than a kilometer, which `distance_km`
    reports so a partial split is not mistaken for a fast one.
    """

    number = serializers.IntegerField(read_only=True)
    seconds = serializers.FloatField(read_only=True)
    distance_km = serializers.FloatField(read_only=True)


# What a person says about a session, declared once for the two requests that
# write it: a PATCH of the session (after a live one ends) and
# `/sessions/log/` (one entered after the fact). Functions rather than shared
# instances, because a DRF field instance belongs to one serializer. Every one
# is optional and nullable on the way in, so an app that never sends them --
# every build before them -- writes sessions exactly as before.


def perceived_effort_field():
    return serializers.IntegerField(
        required=False,
        allow_null=True,
        min_value=0,
        max_value=core_models.MAX_PERCEIVED_EFFORT,
        help_text="How hard it felt, 0 to 100, in the person's own judgement. Never measured.",
    )


def manual_calories_field():
    return serializers.IntegerField(
        required=False,
        allow_null=True,
        min_value=1,
        max_value=core_models.MAX_MANUAL_CALORIES_KCAL,
        help_text=(
            "Calories the person entered themselves, e.g. from a machine's "
            "display. Never measured or estimated by Repbase: show it as the "
            "person's own number, not as a reading."
        ),
    )


def manual_distance_field():
    return serializers.DecimalField(
        max_digits=7,
        decimal_places=3,
        required=False,
        allow_null=True,
        min_value=core_models.MIN_MANUAL_DISTANCE_KM,
        max_value=core_models.MAX_MANUAL_DISTANCE_KM,
        help_text=(
            "A distance the person typed in, in kilometres. When the session "
            "has no GPS or Apple Health distance it also becomes "
            "recorded_distance_km, so it counts towards gear and totals; "
            "clearing it clears that."
        ),
    )


def session_notes_field():
    return serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=core_models.MAX_SESSION_NOTES_LENGTH,
        help_text="The person's own notes on the session.",
    )


def activity_details_field():
    # A DictField rather than a JSONField, so the contract says "object" and
    # a list or a bare number is refused before the registry is asked.
    return serializers.DictField(
        required=False,
        help_text=(
            "Activity-specific values the person entered (rounds, a style, a "
            "pool length). Only the keys the workout's activity allows are "
            "accepted; an unknown key or a wrong type is a 400 naming the key. "
            "A key sent as null is dropped. The whole object is replaced; "
            "send {} to clear it."
        ),
    )


class WorkoutSessionSerializer(serializers.ModelSerializer):
    health_summary = HealthWorkoutSummarySerializer(read_only=True, allow_null=True)
    repbase_user = serializers.PrimaryKeyRelatedField(read_only=True)
    #: allow_null for the same reason workout_type has it, which is the whole
    #: bug: without it DRF does not send null when workout is None, it drops
    #: the key entirely, and the generated client decodes the key as required
    #: and throws. Deleting a workout template sets workout to NULL on every
    #: session that used it, so one deletion made a user's whole training
    #: history undecodable -- and a route upload answered 200 and then failed
    #: in the app, for points the server had already stored.
    workout_name = serializers.CharField(
        source="workout.name",
        read_only=True,
        allow_null=True,
    )
    #: The sport, so a client can tell what counts as having trained:
    #: sets for a lifting session, distance or time for a run.
    #: A session whose template was deleted has none, hence allow_null.
    workout_type = serializers.CharField(
        source="workout.workout_type",
        read_only=True,
        allow_null=True,
    )
    duration_seconds = serializers.FloatField(read_only=True, allow_null=True)
    cardio_machine = serializers.ChoiceField(
        choices=CardioMachine.choices,
        read_only=True,
        allow_null=True,
    )
    route_distance_km = serializers.FloatField(read_only=True, allow_null=True)
    pace_seconds_per_km = serializers.FloatField(read_only=True, allow_null=True)
    moving_pace_seconds_per_km = serializers.FloatField(
        read_only=True, allow_null=True
    )
    average_speed_kmh = serializers.FloatField(read_only=True, allow_null=True)
    max_speed_kmh = serializers.FloatField(read_only=True, allow_null=True)
    moving_seconds = serializers.FloatField(read_only=True, allow_null=True)
    elevation_gain_m = serializers.FloatField(read_only=True, allow_null=True)
    elevation_loss_m = serializers.FloatField(read_only=True, allow_null=True)
    splits = SessionSplitSerializer(many=True, read_only=True)
    logged_set_count = serializers.SerializerMethodField()
    #: The workout's activity (`core.activities`), the more specific word
    #: beside `workout_type`. A plain string so the list can grow; null for a
    #: session whose workout was deleted, like `workout_type`. Read through
    #: `activity_or_default` so a row written around save() is never "".
    activity = serializers.CharField(
        source="workout.activity_or_default",
        read_only=True,
        allow_null=True,
    )
    # Writable on PATCH whatever the status, a completed session included:
    # "How hard was it?" is asked after Finish, of a session that is already
    # over. Nothing that was recorded is writable here, only what was said.
    perceived_effort = perceived_effort_field()
    manual_calories_kcal = manual_calories_field()
    manual_distance_km = manual_distance_field()
    notes = session_notes_field()
    activity_details = activity_details_field()
    #: Logged after the fact through `/sessions/log/`, rather than recorded.
    is_manual_entry = serializers.BooleanField(read_only=True)

    #: Added to a response the app already decodes; see core.schema.
    optional_response_fields = frozenset({
        "health_summary",
        "activity",
        "perceived_effort",
        "manual_calories_kcal",
        "manual_distance_km",
        "notes",
        "activity_details",
        "is_manual_entry",
    })

    class Meta:
        model = WorkoutSession
        fields = [
            "health_summary",
            "id",
            "repbase_user",
            "workout",
            "workout_name",
            "workout_type",
            "activity",
            "status",
            "started_at",
            "ended_at",
            "duration_seconds",
            "cardio_machine",
            "cardio_seconds",
            "cardio_distance_km",
            "health_distance_km",
            "recorded_distance_km",
            "gear",
            "route_distance_km",
            "pace_seconds_per_km",
            "moving_pace_seconds_per_km",
            "average_speed_kmh",
            "max_speed_kmh",
            "moving_seconds",
            "elevation_gain_m",
            "elevation_loss_m",
            "splits",
            "logged_set_count",
            "perceived_effort",
            "manual_calories_kcal",
            "manual_distance_km",
            "notes",
            "activity_details",
            "is_manual_entry",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "recorded_distance_km",
            "id",
            "repbase_user",
            "logged_set_count",
            "workout_name",
            "workout_type",
            "activity",
            "is_manual_entry",
            "status",
            "started_at",
            "ended_at",
            "duration_seconds",
            "cardio_machine",
            "cardio_seconds",
            "cardio_distance_km",
            "health_distance_km",
            "route_distance_km",
            "pace_seconds_per_km",
            "moving_pace_seconds_per_km",
            "average_speed_kmh",
            "max_speed_kmh",
            "moving_seconds",
            "elevation_gain_m",
            "elevation_loss_m",
            "splits",
            "created_at",
            "updated_at",
        ]

    def validate_workout(self, value):
        if value and value.owner_id != self.context["request"].user.repbase_profile.id:
            raise serializers.ValidationError("Workout does not belong to this user.")
        return value

    def validate_gear(self, value):
        """Gear must be the user's, and must suit the sport.

        A bike is not worn on a run. Refusing here keeps a shoe's mileage
        meaning what it says: the distance covered in that shoe, not the
        distance of whatever session it happened to be attached to.
        """
        if value is None:
            return value

        owner = self.context["request"].user.repbase_profile
        if value.owner_id != owner.id:
            raise serializers.ValidationError("Gear does not belong to this user.")
        if value.retired_at is not None:
            raise serializers.ValidationError("That gear has been retired.")

        workout = getattr(self.instance, "workout", None)
        if workout is not None:
            allowed = Gear.WORKOUT_TYPES.get(value.kind, ())
            if workout.workout_type not in allowed:
                raise serializers.ValidationError(
                    f"A {value.get_kind_display().lower()} cannot be used for a "
                    f"{workout.get_workout_type_display().lower()} session."
                )
        return value

    def validate(self, attrs):
        # Details are checked against the activity of the workout the session
        # will belong to: the one this request names, else the one it has.
        if "activity_details" in attrs:
            workout = attrs.get("workout", getattr(self.instance, "workout", None))
            activity = workout.activity_or_default if workout is not None else None
            attrs["activity_details"] = checked_activity_details(
                activity, attrs["activity_details"]
            )
        return attrs

    def create(self, validated_data):
        # A new session has no track and no Health import yet, so a typed-in
        # distance is the only distance it has. See WorkoutSession.set_manual_distance.
        if validated_data.get("manual_distance_km") is not None:
            validated_data["recorded_distance_km"] = validated_data["manual_distance_km"]
        return super().create(validated_data)

    def update(self, instance, validated_data):
        """Write only what the request changed.

        ModelSerializer saves every column, which made a PATCH of one field a
        write of all of them from whatever the instance held when it was
        read. A rating sent while the route upload is still committing would
        then put back the empty route summary and distance the upload had
        just replaced. Saving the named fields leaves the upload's alone.
        """
        changed = []
        if "manual_distance_km" in validated_data:
            changed += instance.set_manual_distance(validated_data.pop("manual_distance_km"))
        for field, value in validated_data.items():
            setattr(instance, field, value)
            changed.append(field)
        instance.save(update_fields=[*dict.fromkeys(changed), "updated_at"])
        return instance

    @extend_schema_field(serializers.IntegerField())
    def get_logged_set_count(self, session):
        """How many sets this session actually recorded.

        A session is finished by tapping Finish, not by logging anything, so a
        completed session can hold nothing at all. Clients need to tell those
        apart from real training without reading every set of every session.

        Uses the annotation the list view adds when it is there, and counts
        directly when it is not, so a single session read is still correct.
        """
        annotated = getattr(session, "logged_set_total", None)
        if annotated is not None:
            return annotated
        return SetEntry.objects.filter(
            session_exercise__session=session,
        ).exclude(weight_kg__isnull=True, reps__isnull=True).count()


#: The shortest and longest session that can be logged after the fact. A
#: minute is the least anybody would bother to type in; a day is the longest a
#: single session could be and still be one.
MIN_LOGGED_SECONDS = 60
MAX_LOGGED_SECONDS = 24 * 60 * 60

#: How far past the server's clock a logged session may end. Phones' clocks
#: drift, and "I just finished" typed a minute ago must not be refused; an hour
#: from now is not something that has happened.
LOGGED_END_TOLERANCE = timedelta(minutes=5)

#: The earliest a logged session may start, and the earliest day it may
#: fulfil. Before anything somebody types into a phone about their own
#: training, and far enough from year 1 that every date sum and zone
#: conversion made with it stays inside the calendar Python can represent.
EARLIEST_LOGGED_START = datetime(1970, 1, 1, tzinfo=datetime_timezone.utc)

#: Said of a start too late to log, whether that shows before the duration is
#: added or only after.
LOGGED_IN_THE_FUTURE = "That would end in the future. Log a session once it is over."


class ActivityLogSerializer(serializers.Serializer):
    # Named without the Request suffix for the reason PlannerSyncSerializer is:
    # the schema appends one, so this is ActivityLogRequest there. Kept out of
    # the docstring, which is published as the component's description.
    """A session entered after the fact: what it was, when, and for how long.

    The workout is one of the caller's, by id, or by name -- found ignoring
    case, or made with this activity when there is none. Either way it must
    already be this activity: a log never changes what a workout is.
    """

    workout = serializers.IntegerField(
        required=False,
        allow_null=True,
        min_value=1,
        max_value=MAX_ID,
        help_text="One of your workouts. Its activity must equal `activity`.",
    )
    workout_name = serializers.CharField(
        required=False,
        allow_null=True,
        max_length=WorkoutTemplate._meta.get_field("name").max_length,
        help_text=(
            "Required when `workout` is absent, ignored when it is given. "
            "Matched to your workouts ignoring case; a new workout with this "
            "activity is made when none matches."
        ),
    )
    activity = ActivityField(help_text="What was done: a slug from the activity list.")
    scheduled_date = serializers.DateField(
        required=False,
        allow_null=True,
        help_text=(
            "The day this fulfils on the schedule. The workout is scheduled "
            "on it if it was not already."
        ),
    )
    started_at = serializers.DateTimeField()
    duration_seconds = serializers.IntegerField(
        min_value=MIN_LOGGED_SECONDS,
        max_value=MAX_LOGGED_SECONDS,
        help_text="How long it lasted. The session ends this long after started_at.",
    )
    perceived_effort = perceived_effort_field()
    manual_calories_kcal = manual_calories_field()
    manual_distance_km = manual_distance_field()
    activity_details = activity_details_field()
    notes = session_notes_field()

    def validate_started_at(self, value):
        """Held to a sane range before anything is added to it.

        The end is the start plus the duration, and a start near the last
        moment there is -- 9999-12-31 -- has no room for that: the sum raised
        OverflowError, a 500 for a request that is merely wrong. A start that
        late ends in the future anyway, so it gets that answer here, before the
        sum. A start near year 1 fails the other way, when it is moved into a
        zone west of UTC to find the day the session is filed under.
        """
        if value < EARLIEST_LOGGED_START:
            raise serializers.ValidationError("Log a session that started in 1970 or later.")
        if value > timezone.now() + LOGGED_END_TOLERANCE:
            raise serializers.ValidationError(LOGGED_IN_THE_FUTURE)
        return value

    def validate_scheduled_date(self, value):
        """No further ahead than anything else is ever put on a calendar.

        The horizon a rotation start or a repeating task is held to, in the
        person's own zone; see PLAN_AHEAD_LIMIT_DAYS. And no earlier than a
        session may start, for the reason it may not.
        """
        if value is None:
            return value
        if value < EARLIEST_LOGGED_START.date():
            raise serializers.ValidationError("Use a day in 1970 or later.")
        owner = self.context["request"].user.repbase_profile
        if value > plan_ahead_limit(owner):
            raise serializers.ValidationError(
                "A workout can be scheduled at most a year from today."
            )
        return value

    def validate(self, attrs):
        if attrs.get("workout") is None and not attrs.get("workout_name"):
            raise serializers.ValidationError(
                {"workout_name": "Name the workout, or send the id of one of yours."}
            )
        ended_at = attrs["started_at"] + timedelta(seconds=attrs["duration_seconds"])
        if ended_at > timezone.now() + LOGGED_END_TOLERANCE:
            raise serializers.ValidationError({"started_at": LOGGED_IN_THE_FUTURE})
        attrs["ended_at"] = ended_at
        if "activity_details" in attrs:
            attrs["activity_details"] = checked_activity_details(
                attrs["activity"], attrs["activity_details"]
            )
        return attrs


class SessionRoutePointSerializer(serializers.ModelSerializer):
    class Meta:
        model = SessionRoutePoint
        fields = [
            "id",
            "latitude",
            "longitude",
            "recorded_at",
            "speed_mps",
            "altitude_m",
        ]
        read_only_fields = ["id"]


class SessionRouteUploadSerializer(serializers.Serializer):
    """A batch of GPS fixes recorded during one session."""

    points = SessionRoutePointSerializer(many=True, allow_empty=False)

    def validate_points(self, value):
        if len(value) > 20000:
            raise serializers.ValidationError(
                "Too many points in a single upload."
            )
        return value


class SessionExerciseSerializer(serializers.ModelSerializer):
    exercise_name = serializers.CharField(source="exercise.name", read_only=True)
    planned_sets = WorkoutPlannedSetSerializer(many=True, read_only=True, allow_null=True,
        help_text="Immutable plan snapshot at session creation. Null is unknown historical data; [] is a known empty plan. Never completed sets.")
    workout_exercise_id = serializers.IntegerField(read_only=True, allow_null=True)
    rest_seconds = serializers.IntegerField(read_only=True, allow_null=True)
    superset_group = serializers.IntegerField(read_only=True, allow_null=True)
    optional_response_fields = frozenset({"planned_sets", "workout_exercise_id", "rest_seconds", "superset_group"})

    class Meta:
        model = SessionExercise
        fields = ["id", "session", "exercise", "exercise_name", "order", "notes",
                  "planned_sets", "workout_exercise_id", "rest_seconds", "superset_group"]
        read_only_fields = ["id", "exercise_name"]

    def validate(self, attrs):
        profile = self.context["request"].user.repbase_profile
        session = attrs.get("session", getattr(self.instance, "session", None))
        exercise = attrs.get("exercise", getattr(self.instance, "exercise", None))
        if session and session.repbase_user_id != profile.id:
            raise serializers.ValidationError("Session does not belong to this user.")
        if exercise and exercise.created_by_id not in (None, profile.id):
            raise serializers.ValidationError("Exercise is not available to this user.")
        if self.instance and (session != self.instance.session or exercise != self.instance.exercise):
            raise serializers.ValidationError("A recorded session exercise cannot change its source exercise or session.")
        return attrs

    def create(self, validated_data):
        # Added during a session, not copied from a plan. Historical rows stay
        # null through the additive migration; new manual additions are known.
        return super().create({**validated_data, "planned_sets": []})


#: The most exercises one reorder may name. A session is copied from a plan of
#: at most 200 (`exercise_plan`'s own limit), and this is a bound on the
#: request rather than a rule about training.
MAX_REORDERED_SESSION_EXERCISES = 200


class SessionReorderSerializer(serializers.Serializer):
    # Named without the Request suffix for the reason PlannerSyncSerializer is:
    # the schema appends one, so this is SessionReorderRequest there. Kept out
    # of the docstring, which is published as the component's description.
    """A session's exercises, in the order they should now be in.

    The whole list rather than a move of one row. The app holds the order it
    is drawing, so it can say it in full, and a full list can be checked: it
    must be exactly this session's exercises, each once, or it is refused --
    which means a stale screen fails loudly instead of quietly shuffling rows
    it never saw.
    """

    session_exercises = serializers.ListField(
        child=serializers.IntegerField(min_value=1, max_value=MAX_ID),
        max_length=MAX_REORDERED_SESSION_EXERCISES,
        help_text=(
            "Every SessionExercise id of this session, each exactly once, in "
            "the new order. The first becomes order 1."
        ),
    )

    def validate_session_exercises(self, value):
        if len(value) != len(set(value)):
            raise serializers.ValidationError("Each exercise may appear only once.")
        return value


class SetEntrySerializer(serializers.ModelSerializer):
    # `set_type` is inferred from the model, which already makes it what it
    # needs to be: optional on create and on PATCH, so an older app that never
    # sends it keeps logging normal sets, and optional in the response, so a
    # newer app still reads a server that predates it. Its choices are named
    # SetTypeEnum in the schema by ENUM_NAME_OVERRIDES.
    class Meta:
        model = SetEntry
        fields = [
            "id",
            "session_exercise",
            "set_number",
            "weight_kg",
            "reps",
            "distance_km",
            "completed_at",
            "set_type",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "created_at", "updated_at"]

    def validate_session_exercise(self, value):
        profile_id = self.context["request"].user.repbase_profile.id
        if value.session.repbase_user_id != profile_id:
            raise serializers.ValidationError("Session does not belong to this user.")
        return value


class BodyWeightEntrySerializer(serializers.ModelSerializer):
    owner = serializers.PrimaryKeyRelatedField(read_only=True)

    class Meta:
        model = BodyWeightEntry
        fields = [
            "id",
            "owner",
            "weight_kg",
            "recorded_at",
            "notes",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "owner", "created_at", "updated_at"]


class ExerciseProgressPointSerializer(serializers.Serializer):
    completed_at = serializers.DateTimeField()
    weight_kg = serializers.DecimalField(max_digits=7, decimal_places=2)
    reps = serializers.IntegerField()
    volume_kg = serializers.DecimalField(max_digits=12, decimal_places=2)
    #: Which session the set belongs to, so progress can be charted per
    #: workout. Grouping by date instead would merge two sessions trained on
    #: the same day into a single point.
    session = serializers.IntegerField()


#: Belongs beside PUBLIC_KILOGRAMS and NUTRITION_DECIMAL at lines 431-438, and
#: is down here only because this block is appended. Same 12/2 shape as
#: ExerciseProgressPointSerializer.volume_kg, so one lift's volume has one
#: shape wherever the API reports it.
VOLUME_DECIMAL = serializers.DecimalField(max_digits=12, decimal_places=2)


def nutrition_amount(row, field):
    """One food's contribution to a meal: its per-serving figure times servings.

    The arithmetic `FoodEntrySerializer._total` runs on a live entry, lifted out
    of that class so a posted meal and the meal it was copied from add up the
    same way. Returns the raw Decimal; the caller renders it, because a meal
    total is the sum of these and strings do not add.
    """
    return (getattr(row, field) or Decimal("0")) * (row.servings or Decimal("0"))


class SummarisableSnapshot:
    """A posted workout or recipe that can be sent without its rows.

    A feed page draws a card from a title and three figures; the exercises
    and the foods are for whoever opens the post. A list asked for with
    `?attachments=summary` puts `"attachments": "summary"` in the serializer
    context, and a snapshot then sends its figures from the columns stored
    when it was published and leaves the fields named in
    `withheld_in_summary` empty, without reading a row.

    `details_included` says which it was. An empty `exercises` on a summary
    is "not sent", not "none": `exercise_count` beside it has the real
    number, and the post's own URL has the rows.

    The withheld fields are taken out in `get_fields`, where the context is
    known, so nothing ever evaluates the relation behind them. The schema is
    generated without a context and describes every field.
    """

    #: {field name: a callable giving its empty value}.
    withheld_in_summary = {}

    #: The stored column that is null until the figures have been added up.
    summarised_marker = None

    @property
    def is_summary(self):
        return self.context.get("attachments") == "summary"

    def reads_stored_figures(self, snapshot):
        """Whether to answer from the stored columns: a summary was asked
        for, and this snapshot has them. One written by the release before
        these columns has not, and is added up from its rows like a full
        card -- a query or two for that card, rather than a zero."""
        return self.is_summary and getattr(snapshot, self.summarised_marker) is not None

    def get_fields(self):
        fields = super().get_fields()
        if self.is_summary:
            for name in self.withheld_in_summary:
                fields.pop(name, None)
        return fields

    def to_representation(self, snapshot):
        data = super().to_representation(snapshot)
        if self.is_summary:
            for name, empty in self.withheld_in_summary.items():
                data[name] = empty()
        return data

    @extend_schema_field(serializers.BooleanField())
    def get_details_included(self, snapshot):
        return not self.is_summary


class PostWorkoutExerciseSerializer(serializers.ModelSerializer):
    """One exercise inside a posted workout."""

    # Declared rather than left to `read_only_fields`, which strips `allow_null`
    # off a model field it marks read-only. Without these the schema promises
    # numbers where a bodyweight set, an unlogged set and a lifting exercise all
    # send null, and every such post fails to decode in a generated client.
    top_set_weight_kg = serializers.DecimalField(
        max_digits=7, decimal_places=2, read_only=True, allow_null=True
    )
    top_set_reps = serializers.IntegerField(read_only=True, allow_null=True)
    total_reps = serializers.IntegerField(read_only=True, allow_null=True)
    volume_kg = serializers.DecimalField(
        max_digits=12, decimal_places=2, read_only=True, allow_null=True
    )
    distance_km = serializers.DecimalField(
        max_digits=7, decimal_places=3, read_only=True, allow_null=True
    )

    class Meta:
        model = PostWorkoutExercise
        fields = [
            "id",
            "name",
            "order",
            "set_count",
            "top_set_weight_kg",
            "top_set_reps",
            "total_reps",
            "volume_kg",
            "distance_km",
        ]
        read_only_fields = ["id", "name", "order", "set_count"]


class PostWorkoutSerializer(SummarisableSnapshot, serializers.ModelSerializer):
    """A posted workout, frozen at the moment it was posted.

    The three totals are summed from the exercises nested underneath rather
    than stored, the way `FoodMealSerializer` sums a meal's foods, so a figure
    printed under a card cannot disagree with the rows printed inside it. They
    walk `exercises` and nothing else, so a page of them costs no queries as
    long as the feed prefetches that relation.

    There is no `id` here or on the other two snapshots: each is one-to-one with
    its post, the post's id already identifies it, and an id in this position
    invites a client into thinking it can fetch the workout it came from.
    """

    workout_type = serializers.CharField(read_only=True, allow_null=True)
    #: The activity at post time, a plain string beside `workout_type`; see
    #: core.activities. Null where `workout_type` is: an ad-hoc session.
    activity = serializers.CharField(read_only=True, allow_null=True)
    duration_seconds = serializers.IntegerField(read_only=True, allow_null=True)
    cardio_machine = serializers.CharField(read_only=True, allow_null=True)
    cardio_seconds = serializers.IntegerField(read_only=True, allow_null=True)
    cardio_distance_km = serializers.DecimalField(
        max_digits=7, decimal_places=3, read_only=True, allow_null=True
    )
    route_distance_km = serializers.DecimalField(
        max_digits=7, decimal_places=3, read_only=True, allow_null=True
    )
    pace_seconds_per_km = serializers.IntegerField(read_only=True, allow_null=True)
    elevation_gain_m = serializers.DecimalField(
        max_digits=7, decimal_places=1, read_only=True, allow_null=True
    )
    exercises = PostWorkoutExerciseSerializer(many=True, read_only=True)
    exercise_count = serializers.SerializerMethodField()
    total_set_count = serializers.SerializerMethodField()
    total_volume_kg = serializers.SerializerMethodField()
    details_included = serializers.SerializerMethodField()

    #: Added to a response the app already decodes; see core.schema.
    optional_response_fields = frozenset({"activity", "details_included"})
    #: Left empty when a page asks for summaries; see SummarisableSnapshot.
    withheld_in_summary = {"exercises": list}
    summarised_marker = "exercise_count"

    class Meta:
        model = PostWorkout
        fields = [
            "title",
            "workout_type",
            "activity",
            "performed_at",
            "duration_seconds",
            "cardio_machine",
            "cardio_seconds",
            "cardio_distance_km",
            "route_distance_km",
            "pace_seconds_per_km",
            "elevation_gain_m",
            "exercises",
            "exercise_count",
            "total_set_count",
            "total_volume_kg",
            "details_included",
        ]
        read_only_fields = ["title", "performed_at", "exercises"]

    @extend_schema_field(serializers.IntegerField())
    def get_exercise_count(self, snapshot):
        if self.reads_stored_figures(snapshot):
            return snapshot.exercise_count
        return len(snapshot.exercises.all())

    @extend_schema_field(serializers.IntegerField())
    def get_total_set_count(self, snapshot):
        if self.reads_stored_figures(snapshot):
            return snapshot.total_set_count
        return sum(exercise.set_count for exercise in snapshot.exercises.all())

    @extend_schema_field(serializers.DecimalField(
        max_digits=12, decimal_places=2, allow_null=True
    ))
    def get_total_volume_kg(self, snapshot):
        # Null, not zero, when no exercise logged a load: a bodyweight session
        # and a session nobody filled in must not both read "0 kg".
        if self.reads_stored_figures(snapshot):
            if snapshot.total_volume_kg is None:
                return None
            return VOLUME_DECIMAL.to_representation(snapshot.total_volume_kg)
        volumes = [
            exercise.volume_kg
            for exercise in snapshot.exercises.all()
            if exercise.volume_kg is not None
        ]
        if not volumes:
            return None
        return VOLUME_DECIMAL.to_representation(sum(volumes))


class PostMealEntrySerializer(FoodMetadataSerializerMixin, serializers.ModelSerializer):
    """One food inside a posted meal, per serving with its servings beside it."""

    total_calories = serializers.SerializerMethodField()
    total_protein_grams = serializers.SerializerMethodField()
    total_carbohydrate_grams = serializers.SerializerMethodField()
    total_fat_grams = serializers.SerializerMethodField()

    class Meta:
        model = PostMealEntry
        fields = [
            "id",
            *FOOD_METADATA_FIELDS,
            "name",
            "servings",
            "calories",
            "protein_grams",
            "carbohydrate_grams",
            "fat_grams",
            "total_calories",
            "total_protein_grams",
            "total_carbohydrate_grams",
            "total_fat_grams",
            "position",
        ]
        read_only_fields = [
            "id",
            *FOOD_METADATA_FIELDS,
            "name",
            "servings",
            "calories",
            "protein_grams",
            "carbohydrate_grams",
            "fat_grams",
            "position",
        ]

    def _total(self, entry, field):
        return NUTRITION_DECIMAL.to_representation(nutrition_amount(entry, field))

    @extend_schema_field(serializers.DecimalField(max_digits=10, decimal_places=2))
    def get_total_calories(self, entry):
        return self._total(entry, "calories")

    @extend_schema_field(serializers.DecimalField(max_digits=10, decimal_places=2))
    def get_total_protein_grams(self, entry):
        return self._total(entry, "protein_grams")

    @extend_schema_field(serializers.DecimalField(max_digits=10, decimal_places=2))
    def get_total_carbohydrate_grams(self, entry):
        return self._total(entry, "carbohydrate_grams")

    @extend_schema_field(serializers.DecimalField(max_digits=10, decimal_places=2))
    def get_total_fat_grams(self, entry):
        return self._total(entry, "fat_grams")


class PostMealSerializer(SummarisableSnapshot, serializers.ModelSerializer):
    """A posted meal, frozen at the moment it was posted.

    Totals are derived from the foods nested underneath, exactly as
    `FoodMealSerializer` derives them from a live meal, and rendered through the
    same `NUTRITION_DECIMAL` so a frozen calorie count has the same shape on the
    wire as a live one.
    """

    entries = PostMealEntrySerializer(many=True, read_only=True)
    total_calories = serializers.SerializerMethodField()
    total_protein_grams = serializers.SerializerMethodField()
    total_carbohydrate_grams = serializers.SerializerMethodField()
    total_fat_grams = serializers.SerializerMethodField()
    entry_count = serializers.SerializerMethodField()
    details_included = serializers.SerializerMethodField()

    #: Added to a response the app already decodes; see core.schema.
    optional_response_fields = frozenset({"entry_count", "details_included"})
    #: The foods and the method are what opening a recipe is for.
    withheld_in_summary = {"entries": list, "cooking_instructions": str}
    summarised_marker = "entry_count"

    class Meta:
        model = PostMeal
        fields = [
            "name",
            "date",
            "entries",
            "cooking_instructions",
            "total_calories",
            "total_protein_grams",
            "total_carbohydrate_grams",
            "total_fat_grams",
            "entry_count",
            "details_included",
        ]
        read_only_fields = ["name", "date", "entries", "cooking_instructions"]

    @extend_schema_field(serializers.IntegerField())
    def get_entry_count(self, snapshot):
        if self.reads_stored_figures(snapshot):
            return snapshot.entry_count
        return len(snapshot.entries.all())

    def _total(self, snapshot, field):
        if self.reads_stored_figures(snapshot):
            return NUTRITION_DECIMAL.to_representation(getattr(snapshot, f"total_{field}"))
        total = sum(
            nutrition_amount(entry, field) for entry in snapshot.entries.all()
        ) or Decimal("0")
        return NUTRITION_DECIMAL.to_representation(total)

    @extend_schema_field(serializers.DecimalField(max_digits=10, decimal_places=2))
    def get_total_calories(self, snapshot):
        return self._total(snapshot, "calories")

    @extend_schema_field(serializers.DecimalField(max_digits=10, decimal_places=2))
    def get_total_protein_grams(self, snapshot):
        return self._total(snapshot, "protein_grams")

    @extend_schema_field(serializers.DecimalField(max_digits=10, decimal_places=2))
    def get_total_carbohydrate_grams(self, snapshot):
        return self._total(snapshot, "carbohydrate_grams")

    @extend_schema_field(serializers.DecimalField(max_digits=10, decimal_places=2))
    def get_total_fat_grams(self, snapshot):
        return self._total(snapshot, "fat_grams")


class PostPlannerEntrySerializer(serializers.ModelSerializer):
    """A posted planner item, frozen at the moment it was posted."""

    kind = serializers.CharField(read_only=True)
    category = serializers.CharField(read_only=True)
    scheduled_time = serializers.TimeField(read_only=True, allow_null=True)

    class Meta:
        model = PostPlannerEntry
        fields = [
            "kind",
            "title",
            "category",
            "scheduled_date",
            "scheduled_time",
            "is_complete",
        ]
        read_only_fields = ["title", "scheduled_date", "is_complete"]


class VideoVariantSerializer(serializers.Serializer):
    width = serializers.IntegerField()
    height = serializers.IntegerField()
    size_bytes = serializers.IntegerField()
    url = serializers.CharField(allow_null=True)


class PostVideoSerializer(serializers.ModelSerializer):
    """A post's clip, as its reader may see it.

    `status` and `content_type` go out as plain strings, as `kind` does on a
    post. A choice field would add a `status` enum to the contract, and
    drf-spectacular resolves two enums of the same field name by renaming
    both -- so the session status enum the generated clients already use
    would change its name because of a field on a different object.
    """

    url = serializers.SerializerMethodField()
    thumbnail_url = serializers.SerializerMethodField()
    variants = serializers.SerializerMethodField()
    status = serializers.CharField(read_only=True)
    content_type = serializers.CharField(read_only=True)

    class Meta:
        model = PostVideo
        fields = [
            "url",
            "content_type",
            "duration_ms",
            "width",
            "height",
            "has_audio",
            "status",
            "processing_state",
            "processing_error",
            "thumbnail_url",
            "variants",
        ]
        read_only_fields = fields

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_url(self, video):
        """Signed, like a photo's: the link is the authorisation."""
        if video.post.moderation_status != 'approved' or video.post.moderation_child_hold:
            return None
        if video.processing_state != 'ready':
            return None
        if video.variants:
            if video.status != 'approved':
                return None
            from .video_pipeline_views import asset_url
            return asset_url(video, video.variants[0]['key'], self.context.get('request'))
        return signed_media_url(video.file, self.context.get("request"))

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_thumbnail_url(self, video):
        if video.post.moderation_status != 'approved' or video.post.moderation_child_hold:
            return None
        if video.processing_state != 'ready' or video.status != 'approved' or not video.thumbnail_key:
            return None
        from .video_pipeline_views import asset_url
        return asset_url(video, video.thumbnail_key, self.context.get('request'))

    @extend_schema_field(VideoVariantSerializer(many=True))
    def get_variants(self, video):
        if video.post.moderation_status != 'approved' or video.post.moderation_child_hold:
            return []
        if video.processing_state != 'ready' or video.status != 'approved':
            return []
        from .video_pipeline_views import asset_url
        return [{'width': v['width'], 'height': v['height'], 'size_bytes': v['size_bytes'],
            'url': asset_url(video, v['key'], self.context.get('request'))} for v in video.variants]


def video_for(post, context):
    """The clip a reader is shown on this post, or None.

    An approved clip goes to whoever may see the post. One still waiting for
    review, or refused, is shown to its author alone, carrying its status so
    the app can say why nobody else sees it yet.

    Read through the select_related cache: the reverse one-to-one raises when
    there is no clip, and that exception is an AttributeError, so getattr's
    default is the "no clip" answer and no query is made either way.
    """
    video = getattr(post, "video", None)
    if video is None:
        return None
    if video.status != PostVideo.Status.APPROVED:
        request = context.get("request")
        viewer = getattr(getattr(request, "user", None), "repbase_profile", None)
        if viewer is None or post.author_id != viewer.id:
            return None
    return PostVideoSerializer(video, context=context).data


class CreditedPersonSerializer(serializers.ModelSerializer):
    """Whoever a credit line names: enough to print "by Mia Chen" and link to
    the profile, and nothing a credit does not need. A whole public profile
    here would be a second author on every card."""

    username = serializers.CharField(source="user.username", read_only=True)
    first_name = serializers.CharField(source="user.first_name", read_only=True)
    last_name = serializers.CharField(source="user.last_name", read_only=True)
    profile_photo_url = serializers.SerializerMethodField()

    class Meta:
        model = RepbaseUser
        fields = ["id", "username", "first_name", "last_name", "profile_photo_url"]
        read_only_fields = fields

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_profile_photo_url(self, profile):
        return profile_photo_url_for(profile, self.context.get("request"))


class PostSourceSerializer(serializers.Serializer):
    """The post a take answers, as its credit line.

    Present on every take and null on everything else. When the reader may
    not see the source -- it was deleted, taken down, made private, its
    author blocked them or was suspended -- `available` is false and every
    other field is null: the card can say the original is unavailable, and
    nothing here says what it was or whose.
    """

    available = serializers.BooleanField(read_only=True)
    post_id = serializers.IntegerField(read_only=True, allow_null=True)
    #: Where the chain of takes started, when the reader may see that post.
    #: Equal to `post_id` for a take of an original.
    original_post_id = serializers.IntegerField(read_only=True, allow_null=True)
    kind = serializers.CharField(read_only=True, allow_null=True)
    author = CreditedPersonSerializer(read_only=True, allow_null=True)
    #: The source's workout title or recipe name. Null for a photo or video.
    title = serializers.CharField(read_only=True, allow_null=True)
    #: The version of the source's workout or recipe this take was made from.
    attachment_version = serializers.IntegerField(read_only=True, allow_null=True)


class PostSoundSerializer(serializers.Serializer):
    """The sound a post's clip is set to, as its credit line."""

    id = serializers.IntegerField(read_only=True)
    title = serializers.CharField(read_only=True)
    duration_ms = serializers.IntegerField(read_only=True, allow_null=True)
    owner = CreditedPersonSerializer(read_only=True)
    #: True on the post the sound was first made from.
    is_original = serializers.BooleanField(read_only=True)


UNAVAILABLE_SOURCE = {
    "available": False,
    "post_id": None,
    "original_post_id": None,
    "kind": None,
    "author": None,
    "title": None,
    "attachment_version": None,
}


class PostCredits:
    """The sources and sounds one reader may be shown, for a whole page.

    Loaded at most once per response and only for what is on it: one query
    for the sources of the page's takes, which is also the visibility check,
    and one for its sounds plus one for blocks. A page with no takes and no
    sounds -- every page, until those ship -- costs nothing.

    Reposted originals are gathered with the rows that carry them, so the
    card nested in a repost reads its credit from the same load.
    """

    def __init__(self, viewer, posts):
        from .models import Sound
        from .publication import sounds_shown_to
        from .views import visible_posts_for

        rows = []
        for post in posts:
            rows.append(post)
            if post.repost_of_id is not None:
                rows.append(post.repost_of)
        wanted = {
            pk for row in rows if row.is_take
            for pk in (row.source_post_id, row.original_post_id) if pk is not None
        }
        self.sources = {}
        if wanted and viewer is not None:
            # visible_posts_for is the rule; nothing about who may see a
            # source is restated here.
            self.sources = {
                source.pk: source
                for source in visible_posts_for(viewer, Post.objects.filter(pk__in=wanted))
                .select_related("author__user", "workout", "meal")
            }
        sound_ids = {row.sound_id for row in rows if row.sound_id is not None}
        self.sounds = {}
        if sound_ids and viewer is not None:
            loaded = list(Sound.objects.filter(pk__in=sound_ids).select_related("owner__user"))
            shown = sounds_shown_to(viewer, loaded)
            self.sounds = {sound.pk: sound for sound in loaded if sound.pk in shown}

    def source_of(self, post, context):
        if not post.is_take:
            return None
        source = self.sources.get(post.source_post_id)
        if source is None:
            return UNAVAILABLE_SOURCE
        snapshot = getattr(source, "workout", None) or getattr(source, "meal", None)
        return PostSourceSerializer(
            {
                "available": True,
                "post_id": source.pk,
                "original_post_id": (
                    post.original_post_id if post.original_post_id in self.sources else None
                ),
                "kind": source.kind,
                "author": source.author,
                "title": getattr(snapshot, "title", None) or getattr(snapshot, "name", None),
                "attachment_version": post.source_attachment_version,
            },
            context=context,
        ).data

    def sound_of(self, post, context):
        sound = self.sounds.get(post.sound_id)
        if sound is None:
            return None
        return PostSoundSerializer(
            {
                "id": sound.pk,
                "title": sound.title,
                "duration_ms": sound.duration_ms,
                "owner": sound.owner,
                "is_original": sound.origin_post_id == post.pk,
            },
            context=context,
        ).data


def credits_for(serializer, post):
    """The page's `PostCredits`, loaded on first use and kept in the context.

    Built by the serializer of the page -- a list, or one post -- so every
    card and every card nested in a repost shares one load. A serializer
    reached with no page behind it loads for its own post and keeps nothing:
    what it loaded would be wrong for the next one.
    """
    cached = serializer.context.get("_post_credits")
    if cached is not None:
        return cached
    request = serializer.context.get("request")
    viewer = getattr(getattr(request, "user", None), "repbase_profile", None)
    if not isinstance(serializer, PostSerializer):
        return PostCredits(viewer, [post])
    parent = serializer.parent
    batch = parent.instance if isinstance(parent, serializers.ListSerializer) else serializer.instance
    if batch is None:
        batch = [post]
    elif isinstance(batch, Post):
        batch = [batch]
    credits = PostCredits(viewer, batch)
    serializer.context["_post_credits"] = credits
    return credits


def audience_of(post):
    """Who can read a post, in one word, the author's profile included.

    `visibility` is what the author chose for this post; a closed profile
    narrows a public post to followers all the same, and a card that said
    "public" over it would be wrong about who is reading.
    """
    if post.visibility == Post.Visibility.PRIVATE:
        return Post.Visibility.PRIVATE
    if post.visibility == Post.Visibility.FOLLOWERS or not post.author.is_profile_public:
        return Post.Visibility.FOLLOWERS
    return Post.Visibility.PUBLIC


class PublicationFieldsMixin(serializers.Serializer):
    """What a post says about its lineage, sound and subject. Shared by the
    card and by the card nested in a repost, which show the same credits.

    Every field here was added to responses the apps already decode, so each
    is optional in the contract (see core.schema) and each is a plain string,
    number or object -- no enum a client generated earlier would refuse.
    """

    is_take = serializers.BooleanField(read_only=True)
    source = serializers.SerializerMethodField()
    sound = serializers.SerializerMethodField()
    hashtags = serializers.ListField(child=serializers.CharField(), read_only=True)
    topics = serializers.ListField(child=serializers.CharField(), read_only=True)
    language = serializers.SerializerMethodField()
    attachment_version = serializers.IntegerField(read_only=True)
    audience = serializers.SerializerMethodField()
    reuse_permission = serializers.CharField(read_only=True)

    PUBLICATION_FIELDS = [
        "is_take",
        "source",
        "sound",
        "hashtags",
        "topics",
        "language",
        "attachment_version",
        "audience",
        "reuse_permission",
        "prompt",
    ]

    #: The prompt the post answers, as its code, or null.
    prompt = serializers.SerializerMethodField()

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_prompt(self, post):
        return post.prompt or None

    @extend_schema_field(PostSourceSerializer(allow_null=True))
    def get_source(self, post):
        return credits_for(self, post).source_of(post, self.context)

    @extend_schema_field(PostSoundSerializer(allow_null=True))
    def get_sound(self, post):
        return credits_for(self, post).sound_of(post, self.context)

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_language(self, post):
        """The caption's language tag, or null when it was never said."""
        return post.language or None

    @extend_schema_field(serializers.CharField())
    def get_audience(self, post):
        return audience_of(post)


class RepostedPostSerializer(PublicationFieldsMixin, serializers.ModelSerializer):
    """The original, as it appears inside a repost.

    Deliberately not `PostSerializer`. That one carries `repost_of`, and a
    serializer that contains itself is a schema no generator can express and a
    depth no reader wants. A repost cannot be reposted, so one level is all
    there is to show.
    """

    author = PublicRepbaseUserSerializer(read_only=True)
    kind = serializers.CharField(read_only=True)
    workout = PostWorkoutSerializer(read_only=True, allow_null=True)
    meal = PostMealSerializer(read_only=True, allow_null=True)
    planner = PostPlannerEntrySerializer(read_only=True, allow_null=True)
    cookbook = PostCookbookSerializer(read_only=True, allow_null=True)
    image_url = serializers.SerializerMethodField()
    feed_image_url = serializers.SerializerMethodField()
    video = serializers.SerializerMethodField()
    published_at = serializers.DateTimeField(read_only=True, allow_null=True)

    class Meta:
        model = Post
        fields = [
            "id",
            "author",
            "kind",
            "image_url",
            "feed_image_url",
            "video",
            "caption",
            "workout",
            "meal",
            "planner",
            "cookbook",
            "created_at",
            "published_at",
            *PublicationFieldsMixin.PUBLICATION_FIELDS,
        ]
        read_only_fields = fields

    #: Added to a response the app already decodes; see core.schema.
    optional_response_fields = frozenset(PublicationFieldsMixin.PUBLICATION_FIELDS)

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_image_url(self, post):
        return signed_media_url(post.image, self.context.get("request"))

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_feed_image_url(self, post):
        return feed_image_url_for(post, self.context.get("request"))

    @extend_schema_field(PostVideoSerializer(allow_null=True))
    def get_video(self, post):
        return video_for(post, self.context)


class PostReplySerializer(serializers.ModelSerializer):
    """A reply, as it appears nested under the comment it answers.

    The same fields as a comment without `replies`, because a reply cannot
    have any -- the model refuses a reply to a reply. Kept a separate class so
    the contract can name the type instead of describing an array of anonymous
    objects, which is what a self-referential field generates.
    """

    author = PublicRepbaseUserSerializer(read_only=True)
    viewer_is_author = serializers.SerializerMethodField()

    class Meta:
        model = PostComment
        fields = [
            "id",
            "post",
            "author",
            "parent",
            "body",
            "viewer_is_author",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields

    def get_viewer_is_author(self, comment) -> bool:
        request = self.context.get("request")
        viewer = getattr(getattr(request, "user", None), "repbase_profile", None)
        return viewer is not None and comment.author_id == viewer.id


class PostCommentSerializer(serializers.ModelSerializer):
    """A comment, and the replies hanging off it.

    `replies` is filled only for a top-level comment, and is never more than
    one deep because the model refuses a reply to a reply. The client can
    therefore render a thread without walking anything.
    """

    author = PublicRepbaseUserSerializer(read_only=True)
    replies = serializers.SerializerMethodField()
    viewer_is_author = serializers.SerializerMethodField()

    class Meta:
        model = PostComment
        fields = [
            "id",
            "post",
            "author",
            "parent",
            "body",
            "replies",
            "viewer_is_author",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "author", "created_at", "updated_at"]

    @extend_schema_field(PostReplySerializer(many=True))
    def get_replies(self, comment):
        if comment.parent_id is not None:
            return []
        request = self.context.get("request")
        viewer = getattr(getattr(request, "user", None), "repbase_profile", None)
        if viewer is None or comment.is_hidden:
            return []
        from .views import visible_comments_for
        # Read endpoints prefetch the filtered set. PATCH responses do not;
        # they must apply the same visibility rules before serializing replies.
        cached = getattr(comment, '_prefetched_objects_cache', {})
        rows = comment.replies.all() if 'replies' in cached else visible_comments_for(viewer, comment.replies.all())
        # Prefetched by the view. Sorting here rather than in the query keeps
        # the prefetch usable: re-ordering it would fetch the rows again.
        replies = sorted(
            rows,
            key=lambda reply: (reply.created_at, reply.id),
        )
        return PostReplySerializer(replies, many=True, context=self.context).data

    def get_viewer_is_author(self, comment) -> bool:
        request = self.context.get("request")
        viewer = getattr(getattr(request, "user", None), "repbase_profile", None)
        return viewer is not None and comment.author_id == viewer.id

    def validate(self, attrs):
        check_public_content({'body': attrs.get('body', '')}, request=self.context.get("request"))
        if self.instance is not None:
            for field in ('post', 'parent'):
                if field in attrs and getattr(attrs[field], 'pk', None) != getattr(self.instance, field + '_id'):
                    raise serializers.ValidationError({field: 'A comment cannot be moved to another thread.'})
        post = attrs.get("post") or getattr(self.instance, "post", None)
        parent = attrs.get("parent")
        if parent is None:
            return attrs
        if parent.post_id != getattr(post, "id", None):
            raise serializers.ValidationError(
                {"parent": "That comment is on a different post."}
            )
        if parent.parent_id is not None:
            raise serializers.ValidationError(
                {"parent": "Reply to the comment itself, not to a reply."}
            )
        return attrs


class PreviousSetSerializer(serializers.Serializer):
    """One set from the last time an exercise was done."""

    exercise = serializers.IntegerField(read_only=True)
    set_number = serializers.IntegerField(read_only=True)
    weight_kg = serializers.DecimalField(
        max_digits=7, decimal_places=2, read_only=True, allow_null=True
    )
    reps = serializers.IntegerField(read_only=True, allow_null=True)
    performed_at = serializers.DateTimeField(read_only=True, allow_null=True)
    #: What kind of set that was. Warm-ups are included like any other set --
    #: the screen this feeds shows what was done last time, warm-ups and all,
    #: and the app decides how to draw them.
    set_type = serializers.ChoiceField(
        choices=core_models.SetType.choices, read_only=True
    )

    #: Added to a response the app already decodes; see core.schema.
    optional_response_fields = frozenset({"set_type"})


class SavedWorkoutResultSerializer(serializers.Serializer):
    """What saving somebody else's posted workout produced.

    The name is returned because it is not always the one on the post: a user
    who already has a "Push Day" gets the copy under a name saying where it
    came from, and the app has to be able to tell them so.
    """

    #: The pk of the saved copy. See the note on SavedMealResultSerializer:
    #: a PrimaryKeyRelatedField documents as a string and returns a number.
    workout = serializers.IntegerField(read_only=True)
    name = serializers.CharField(read_only=True)
    exercise_count = serializers.IntegerField(read_only=True)
    renamed = serializers.BooleanField(read_only=True)
    #: True when this workout was already saved and nothing new was made.
    already_saved = serializers.BooleanField(read_only=True, default=False)


class ReportPostSerializer(serializers.Serializer):
    """What a reporter sends.

    ``reason`` is closed, because the whole point of the list is that reports
    can be counted and triaged. ``detail`` is free text and optional, for the
    case the list does not cover.
    """

    reason = serializers.ChoiceField(choices=PostReport.Reason.choices)
    detail = serializers.CharField(
        max_length=500, required=False, allow_blank=True, default=""
    )


class PostReportResultSerializer(serializers.Serializer):
    """What came of reporting.

    ``already_reported`` rather than an error on a second press: reporting
    twice is far more often someone unsure the first one worked than someone
    with a second complaint, and an error would tell them off for it.
    """

    reason = serializers.CharField(read_only=True)
    already_reported = serializers.BooleanField(read_only=True)


class SavedMealResultSerializer(serializers.Serializer):
    """What saving somebody else's posted meal produced.

    The same shape as `SavedWorkoutResultSerializer` and for the same reason:
    saved meal names are unique per user, so the name it landed under is not
    always the one on the post and the app has to be able to say so.
    """

    #: The pk of the saved copy. An IntegerField rather than a
    #: PrimaryKeyRelatedField: the latter has no queryset to infer from, so
    #: the schema called it a string while the response carried a number,
    #: and the generated client refused to decode its own contract.
    meal = serializers.IntegerField(read_only=True)
    name = serializers.CharField(read_only=True)
    item_count = serializers.IntegerField(read_only=True)
    renamed = serializers.BooleanField(read_only=True)
    #: True when this meal was already saved and nothing new was made.
    already_saved = serializers.BooleanField(read_only=True, default=False)


class PostSerializer(PublicationFieldsMixin, serializers.ModelSerializer):
    """A post as anyone allowed to see it reads it.

    `workout`, `meal` and `planner` are three keys side by side with exactly one
    of them filled in, rather than one field whose type is chosen by `kind`. A
    client built before a fourth kind existed then fails to draw that one post;
    with a discriminated union it fails to decode the whole page around it.

    `kind` and `visibility` go out as plain strings for the same reason: a value
    added later should be a string the client does not recognise, not a decoding
    error. Requests still take a closed set — see `CreatePostSerializer`.

    Every field here is read-only. A post is created from a source it does not
    carry and edited through `UpdatePostSerializer`, so there is no shape in
    which this serializer accepts anything.
    """

    author = PublicRepbaseUserSerializer(read_only=True)
    kind = serializers.CharField(read_only=True)
    visibility = serializers.CharField(read_only=True)
    published_at = serializers.DateTimeField(read_only=True, allow_null=True)
    moderation_status = serializers.CharField(read_only=True)
    # The reverse one-to-one raises rather than returning None when the snapshot
    # is a different kind, which DRF turns into a null for a field that says it
    # allows one. Saying so is also what puts the null in the schema.
    workout = PostWorkoutSerializer(read_only=True, allow_null=True)
    meal = PostMealSerializer(read_only=True, allow_null=True)
    planner = PostPlannerEntrySerializer(read_only=True, allow_null=True)
    cookbook = PostCookbookSerializer(read_only=True, allow_null=True)
    source_id = serializers.SerializerMethodField()
    #: True when this reader has already copied the post into their own.
    #:
    #: Read off the annotation rather than queried, and defaulted to False
    #: for the few paths that serialize a post without it -- a freshly
    #: created one, which nobody can have saved yet.
    viewer_saved = serializers.SerializerMethodField()
    viewer_follows_author = serializers.SerializerMethodField()
    image_url = serializers.SerializerMethodField()
    #: The same picture at card size. Both are sent because they answer
    #: different screens: a feed draws dozens of these and wants the small
    #: one, while opening a post is a deliberate request to see it properly.
    feed_image_url = serializers.SerializerMethodField()
    #: The clip on this post, when there is one this reader may watch. Null
    #: for a post with no clip, and for a clip still waiting for review unless
    #: the reader is its author. Added after the iOS client was generated,
    #: which ignores keys it does not know.
    video = serializers.SerializerMethodField()
    #: Counted by the database, not by the length of a list the client would
    #: otherwise have to be sent. A card shows the number; only the detail page
    #: asks who.
    like_count = serializers.SerializerMethodField()
    comment_count = serializers.SerializerMethodField()
    repost_count = serializers.SerializerMethodField()
    #: Whether the person reading has already done it, so the button can be
    #: drawn in the right state on first paint rather than after a second call.
    #: Whether the reader wrote it. Offering to save your own workout
    #: back into your own workouts is not an offer worth making.
    viewer_is_author = serializers.SerializerMethodField()
    viewer_has_liked = serializers.SerializerMethodField()
    viewer_has_reposted = serializers.SerializerMethodField()
    #: The post being passed on, present only on a repost. A repost cannot
    #: itself be reposted, so this never nests more than one deep -- which is
    #: why it can be a serializer of its own rather than a recursive reference
    #: the schema could not describe.
    repost_of = serializers.SerializerMethodField()
    #: Whether this reader could post a take of this right now, so the
    #: button is offered only where it would work. A hint: the create is what
    #: decides, and it asks again.
    viewer_can_take = serializers.SerializerMethodField()
    #: How many takes of this post anybody could see: published, approved,
    #: public, by an account in good standing. The same number for every
    #: reader, so it is a count of responses and not of who the reader knows.
    take_count = serializers.SerializerMethodField()
    #: How many people have said "I tried this", and whether this reader has.
    tried_count = serializers.SerializerMethodField()
    viewer_has_tried = serializers.SerializerMethodField()

    #: Added to a response the app already decodes; see core.schema.
    optional_response_fields = frozenset([
        *PublicationFieldsMixin.PUBLICATION_FIELDS, "viewer_can_take", "take_count",
        "tried_count", "viewer_has_tried",
    ])

    class Meta:
        model = Post
        fields = [
            "id",
            "author",
            "kind",
            "image_url",
            "feed_image_url",
            "video",
            "caption",
            "visibility",
            "workout",
            "meal",
            "planner",
            "cookbook",
            "source_id",
            "viewer_follows_author",
            "shows_weights",
            "viewer_is_author",
            "like_count",
            "comment_count",
            "repost_count",
            "viewer_has_liked",
            "viewer_has_reposted",
            "viewer_saved",
            "repost_of",
            "created_at",
            "published_at",
            "moderation_status",
            "updated_at",
            *PublicationFieldsMixin.PUBLICATION_FIELDS,
            "viewer_can_take",
            "take_count",
            "tried_count",
            "viewer_has_tried",
        ]
        read_only_fields = [
            "id",
            "author",
            "kind",
            "caption",
            "visibility",
            "workout",
            "meal",
            "planner",
            "source_id",
            "viewer_follows_author",
            "shows_weights",
            "viewer_is_author",
            "like_count",
            "comment_count",
            "repost_count",
            "viewer_has_liked",
            "viewer_has_reposted",
            "viewer_saved",
            "repost_of",
            "created_at",
            "updated_at",
        ]

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_image_url(self, post):
        """The absolute URL of an attached photo, or null when there is none.

        Absolute for the reason a profile photo's is: the app talks to the
        API from a different origin than the one serving the file.
        """
        if post.moderation_status != 'approved' or post.moderation_child_hold:
            return None
        return signed_media_url(post.image, self.context.get("request"))

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_feed_image_url(self, post):
        """The card-sized photo, falling back to the original.

        Never null while `image_url` is set, so a client can draw this one
        field and be right about every post, including the ones made before
        the smaller copy existed.
        """
        if post.moderation_status != 'approved' or post.moderation_child_hold:
            return None
        return feed_image_url_for(post, self.context.get("request"))

    @extend_schema_field(PostVideoSerializer(allow_null=True))
    def get_video(self, post):
        return video_for(post, self.context)

    @extend_schema_field(serializers.IntegerField(allow_null=True))
    def get_source_id(self, post):
        """The workout, meal or planner entry this was made from, for its author.

        Null for everyone else, and null again once the source is deleted. Where
        a stranger's post came from is not a stranger's business; the author
        gets it so their own workout can show that it has been posted, and
        `kind` already says which of the three tables the id belongs to.

        Null as well when the context carries no request — a post rendered
        outside one, from a shell or a management command, shows no source
        rather than showing everybody's.
        """
        request = self.context.get("request")
        if request is None:
            return None
        # Django caches the reverse one-to-one on the user object, and the
        # request holds one user, so this is a query for the page rather than
        # one per post. It is also None for an anonymous user, which the
        # comparison below then refuses.
        profile = getattr(request.user, "repbase_profile", None)
        if profile is None or post.author_id != profile.id:
            return None
        return (
            post.source_session_id
            or post.source_meal_id
            or post.source_planner_entry_id
        )

    @extend_schema_field(serializers.BooleanField())
    def get_viewer_saved(self, post) -> bool:
        """Whether the reader already copied this post into their own.

        Off the annotation, like every other viewer_ field here: the Save
        button is on every card, so asking per row would be a query a card.
        Defaults to False where a post is serialized without the annotation
        -- creating one, where nobody can have saved it yet.
        """
        return bool(getattr(post, "viewer_saved", False))

    @extend_schema_field(serializers.BooleanField())
    def get_viewer_follows_author(self, post):
        """Whether the reader follows this post's author.

        Read off the annotation `views.visible_posts_for` already puts on every
        row it returns, so a page of fifty costs the one subquery that decided
        those fifty were visible in the first place. Asking the follow table per
        row is the one thing this field must never do.

        Two paths have no annotation: the author-scoped queryset behind PATCH
        and DELETE, and a post read by its own URL. There the answer comes
        from the reader's follows, which the author card beside this field
        loads once for the response anyway. It used to be a flat false, which
        was right for the first -- nobody follows themself -- and wrong for
        the second: opening a post by somebody you follow said you did not.
        """
        annotated = getattr(post, "viewer_follows_author", None)
        if annotated is not None:
            return bool(annotated)
        return post.author_id in PublicRepbaseUserSerializer(
            context=self.context
        )._followed_profile_ids

    #: Read off the annotation the queryset added when it is there, and only
    #: counted per row when it is not -- a serializer used on a single object,
    #: such as the one a create reads back, has no annotation behind it.
    def get_like_count(self, post) -> int:
        counted = getattr(post, "like_total", None)
        return counted if counted is not None else (post.repost_of or post).likes.count()

    def get_comment_count(self, post) -> int:
        counted = getattr(post, "comment_total", None)
        if counted is not None:
            return counted
        from .views import visible_comments_for
        viewer = self._viewer()
        return visible_comments_for(viewer, post.comments.all()).count() if viewer else 0

    def get_repost_count(self, post) -> int:
        counted = getattr(post, "repost_total", None)
        return counted if counted is not None else (post.repost_of or post).reposts.count()

    def get_viewer_is_author(self, post) -> bool:
        viewer = self._viewer()
        return viewer is not None and post.author_id == viewer.id

    def get_viewer_has_liked(self, post) -> bool:
        flagged = getattr(post, "viewer_liked", None)
        if flagged is not None:
            return bool(flagged)
        viewer = self._viewer()
        return bool(viewer) and (post.repost_of or post).likes.filter(user=viewer).exists()

    def get_viewer_has_reposted(self, post) -> bool:
        flagged = getattr(post, "viewer_reposted", None)
        if flagged is not None:
            return bool(flagged)
        viewer = self._viewer()
        return bool(viewer) and (post.repost_of or post).reposts.filter(author=viewer).exists()

    def _visible_repost_targets(self):
        """Which reposted originals this viewer may see, for the whole page.

        One query per response rather than one per repost. It asks
        `visible_posts_for` rather than re-stating the visibility rules as an
        annotation: a second opinion about who may see what is exactly the
        thing that drifts, and the drift would be silent and in the unsafe
        direction.
        """
        cached = self.context.get('_visible_repost_targets')
        if cached is not None:
            return cached

        from .views import visible_posts_for

        parent = self.parent
        batch = parent.instance if isinstance(parent, serializers.ListSerializer) else self.instance
        if batch is None:
            batch = []
        elif isinstance(batch, Post):
            batch = [batch]
        wanted = {
            item.repost_of_id for item in batch
            if getattr(item, 'repost_of_id', None) is not None
        }
        viewer = self._viewer()
        visible = set()
        if wanted and viewer is not None:
            visible = set(
                visible_posts_for(viewer, Post.objects.filter(pk__in=wanted))
                .values_list('pk', flat=True)
            )
        self.context['_visible_repost_targets'] = visible
        return visible

    @extend_schema_field(RepostedPostSerializer(allow_null=True))
    def get_repost_of(self, post):
        original = post.repost_of
        if original is None:
            return None
        if original.pk not in self._visible_repost_targets():
            return None
        # Loaded here, for the page, before the nested card asks: on its own
        # it could only load for itself.
        credits_for(self, post)
        return RepostedPostSerializer(original, context=self.context).data

    @extend_schema_field(serializers.IntegerField())
    def get_take_count(self, post):
        # Off the annotation. Zero where a post is serialized without it: a
        # post just created, which nobody can have answered yet.
        return int(getattr(post, "take_total", 0) or 0)

    @extend_schema_field(serializers.IntegerField())
    def get_tried_count(self, post):
        return int(getattr(post, "tried_total", 0) or 0)

    @extend_schema_field(serializers.BooleanField())
    def get_viewer_has_tried(self, post):
        return bool(getattr(post, "viewer_tried", False))

    @extend_schema_field(serializers.BooleanField())
    def get_viewer_can_take(self, post):
        """Mirrors `publication.take_source_for` without asking the database
        again: every fact it needs is already on the row.

        A repost answers for the post it passes on, because that is what a
        take of it would be a take of.
        """
        from .publication import TAKE_KINDS, may_reuse

        viewer = self._viewer()
        target = post.repost_of or post
        if viewer is None or target.kind not in TAKE_KINDS:
            return False
        if not rollout.enabled("takes", viewer):
            return False
        if post.repost_of_id is not None and target.pk not in self._visible_repost_targets():
            return False
        if (
            target.is_hidden
            or target.moderation_status != "approved"
            or target.published_at is None
            or not target.is_open_to_everyone
        ):
            return False

        def follows():
            if target is post:
                return self.get_viewer_follows_author(post)
            # The annotation is about whoever reposted. The original's author
            # is looked up in the reader's follows, which the author cards in
            # this response have loaded already.
            return target.author_id in PublicRepbaseUserSerializer(
                context=self.context
            )._followed_profile_ids

        return may_reuse(viewer, target.author_id, target.reuse_permission, follows)

    def _viewer(self):
        request = self.context.get("request")
        user = getattr(request, "user", None)
        return getattr(user, "repbase_profile", None)


class RecommendationSerializer(serializers.Serializer):
    """Why the For You page put a post where it did.

    `reason` is a short code -- following, interest, similar, discovery,
    new_creator, popular or fresh -- sent as a plain string so a reason added
    later is a value the client does not recognise rather than a decoding
    error. `label` is a sentence fit to show under the post as it is.
    """

    reason = serializers.CharField(read_only=True)
    label = serializers.CharField(read_only=True)


class ForYouPostSerializer(PostSerializer):
    """A post on the For You page: the ordinary card, plus why it is there."""

    recommendation = serializers.SerializerMethodField()

    class Meta(PostSerializer.Meta):
        fields = PostSerializer.Meta.fields + ["recommendation"]
        read_only_fields = PostSerializer.Meta.read_only_fields + ["recommendation"]

    @extend_schema_field(RecommendationSerializer)
    def get_recommendation(self, post):
        reason, label = getattr(post, "_recommendation", ("fresh", "New in the community"))
        return {"reason": reason, "label": label}


class SocialFeaturesSerializer(serializers.Serializer):
    """Which parts of the new Social are on for the account (`core.rollout`).
    Every one may be missing from an older server, and missing means off."""

    new_feed = serializers.BooleanField(read_only=True)
    autoplay = serializers.BooleanField(read_only=True)
    measurement_v2 = serializers.BooleanField(read_only=True)
    measured_ranking = serializers.BooleanField(read_only=True)
    sounds = serializers.BooleanField(read_only=True)
    takes = serializers.BooleanField(read_only=True)
    ranked_for_you = serializers.BooleanField(read_only=True)

    optional_response_fields = frozenset([
        "new_feed", "autoplay", "measurement_v2", "measured_ranking", "sounds", "takes", "ranked_for_you",
    ])


class ForYouPageSerializer(serializers.Serializer):
    """One page of the For You feed, in the shape every cursor page has."""

    next = serializers.CharField(read_only=True, allow_null=True)
    previous = serializers.CharField(read_only=True, allow_null=True)
    results = ForYouPostSerializer(many=True, read_only=True)


class ImpressionSerializer(serializers.Serializer):
    """One post having been on somebody's screen.

    Every figure is bounded. These are the client's own report, and a client
    is free to claim it lingered for a year; the claim is capped here and its
    reach is limited to the reporter's own recommendations and to rates that
    are smoothed over everybody else's views.
    """

    post = serializers.IntegerField(min_value=1)
    #: How long the post was on screen this time.
    dwell_ms = serializers.IntegerField(min_value=0, max_value=10 * 60 * 1000, default=0)
    #: How far into the post's clip this viewing got, when it has one.
    watch_ms = serializers.IntegerField(
        min_value=0, max_value=60 * 60 * 1000, required=False, allow_null=True, default=None
    )
    #: Whether the clip played to its end.
    completed = serializers.BooleanField(default=False)
    surface = serializers.ChoiceField(
        choices=PostView.Surface.choices, default=PostView.Surface.OTHER
    )

    # ---- Schema version 2: one summary of one exposure, measured on the
    # device. All optional here so a version 1 body is still valid; the batch
    # requires `sequence` and `observed_at` of every event when it says 2.
    # In a version 2 batch `dwell_ms` is the whole time on the card, and
    # `watch_ms` is ignored: it is the furthest position a player reached,
    # which is not a measurement of watching. See core.attention for what
    # each figure is bounded by.

    #: This exposure's number within the session, counting up.
    sequence = serializers.IntegerField(min_value=0, max_value=2_000_000_000, required=False)
    #: When the exposure ended, by the device's clock.
    observed_at = serializers.DateTimeField(required=False)
    #: Time visible in the foreground with nothing covering the card.
    active_dwell_ms = serializers.IntegerField(
        min_value=0, max_value=10 * 60 * 1000, required=False, default=0
    )
    #: Time the clip was actually playing. Null when the post has no clip.
    playback_ms = serializers.IntegerField(
        min_value=0, max_value=10 * 60 * 1000, required=False, allow_null=True, default=None
    )
    #: How much of the clip was played, counting each part once.
    coverage_ms = serializers.IntegerField(
        min_value=0, max_value=60 * 60 * 1000, required=False, allow_null=True, default=None
    )
    #: Time spent playing parts already played in this exposure.
    rewatch_ms = serializers.IntegerField(
        min_value=0, max_value=10 * 60 * 1000, required=False, allow_null=True, default=None
    )
    #: The clip could not start, or stalled until the reader left.
    playback_failed = serializers.BooleanField(required=False, default=False)
    #: The workout or recipe sheet was opened during this exposure.
    attachment_opened = serializers.BooleanField(required=False, default=False)
    attachment_read_ms = serializers.IntegerField(
        min_value=0, max_value=10 * 60 * 1000, required=False, default=0
    )


class ImpressionBatchSerializer(serializers.Serializer):
    #: Fifty at most, which is more than two pages of a feed. A client sends
    #: these as it goes, not as one upload at the end of a session.
    events = ImpressionSerializer(many=True, allow_empty=False, max_length=50)
    #: 1, or absent: what apps have always sent. 2: measured summaries, which
    #: need the two ids below. A plain integer, so a later version is a value
    #: this server refuses by name rather than a body it cannot parse.
    schema_version = serializers.IntegerField(required=False, default=1)
    #: Random, made by the device for this batch and sent again unchanged if
    #: the batch is retried. A batch already recorded is not recorded twice.
    batch_id = serializers.UUIDField(required=False)
    #: Random, made by the device for this account's session. Never an
    #: identity: who is reporting comes from the token, always.
    session_id = serializers.UUIDField(required=False)

    def validate_schema_version(self, value):
        if value not in (1, 2):
            raise serializers.ValidationError("This server reads schema versions 1 and 2.")
        return value

    def validate(self, attrs):
        if attrs["schema_version"] == 2:
            missing = {
                name: "Required with schema_version 2."
                for name in ("batch_id", "session_id") if attrs.get(name) is None
            }
            if missing:
                raise serializers.ValidationError(missing)
            for event in attrs["events"]:
                if event.get("sequence") is None or event.get("observed_at") is None:
                    raise serializers.ValidationError(
                        {"events": "Every event needs sequence and observed_at with schema_version 2."}
                    )
        return attrs


class ImpressionResultSerializer(serializers.Serializer):
    #: How many of the posts named were recorded. Posts the reader cannot
    #: see, and their own, are left out without complaint.
    recorded = serializers.IntegerField(read_only=True)
    #: True when this batch had been recorded before and nothing was added.
    duplicate = serializers.BooleanField(read_only=True, default=False)

    #: Added to a response the app already decodes; see core.schema.
    optional_response_fields = frozenset({"duplicate"})


class TopicSerializer(serializers.Serializer):
    """A topic, by its code and the name to show for it."""

    topic = serializers.CharField(read_only=True)
    label = serializers.CharField(read_only=True)


class InterestSerializer(TopicSerializer):
    """One topic the For You page has picked up about the reader."""

    #: From 0 to 1: how much it counts toward what they are shown.
    strength = serializers.FloatField(read_only=True)
    #: Named by the reader -- in onboarding or on their profile -- rather
    #: than only inferred from what they did.
    declared = serializers.BooleanField(read_only=True)


class ForYouPreferencesSerializer(serializers.Serializer):
    """What the reader has chosen about their For You page, and what it has
    picked up about them -- the second so the first can be informed."""

    personalized = serializers.BooleanField(read_only=True)
    #: Topic codes never to be shown, each one of `hideable_topics`.
    hidden_topics = serializers.ListField(child=serializers.CharField(), read_only=True)
    #: When the reader last started fresh, if ever.
    history_cleared_at = serializers.DateTimeField(read_only=True, allow_null=True)
    #: Strongest first. Empty when personalisation is off: nothing is used.
    interests = InterestSerializer(many=True, read_only=True)
    #: Every topic that may be hidden, in the order to offer them.
    hideable_topics = TopicSerializer(many=True, read_only=True)
    #: Topic codes the reader added as interests of their own, each one of
    #: `addable_topics` when it was added.
    added_topics = serializers.ListField(child=serializers.CharField(), read_only=True)
    #: Every topic that may be added as an interest, in the order to offer
    #: them: what can be hidden, the disciplines, then the exercises most
    #: people are posting lately.
    addable_topics = TopicSerializer(many=True, read_only=True)


class UpdateForYouPreferencesSerializer(serializers.Serializer):
    """A change to the reader's For You choices. Any field may be left out.

    Topics are plain strings checked here rather than an enum in the
    contract, so a topic added later is not a value an older app cannot send
    or decode. A topic is hidden or added, never both: a change to one list
    takes its topics out of the other, and a change to both at once may not
    put a topic in each.
    """

    personalized = serializers.BooleanField(required=False)
    hidden_topics = serializers.ListField(
        child=serializers.CharField(max_length=40), required=False, allow_empty=True, max_length=20
    )
    added_topics = serializers.ListField(
        child=serializers.CharField(max_length=160), required=False, allow_empty=True,
        max_length=MAX_ADDED_TOPICS,
    )

    def validate_added_topics(self, value):
        from .recommendations import addable_topics

        # What is offered changes as exercises come and go from the most
        # posted; one the reader already added stays theirs to keep.
        offered = set(addable_topics(must_answer=True)) | set(self.context.get("added_topics", ()))
        unknown = sorted(set(value) - offered)
        if unknown:
            raise serializers.ValidationError(
                f"Not a topic that can be added: {', '.join(unknown)}. "
                "Use any of `addable_topics` from the preferences."
            )
        # Once each, in the order they were given.
        return list(dict.fromkeys(value))

    def validate_hidden_topics(self, value):
        from .recommendations import HIDEABLE_TOPICS

        unknown = sorted(set(value) - set(HIDEABLE_TOPICS))
        if unknown:
            raise serializers.ValidationError(
                f"Not a topic that can be hidden: {', '.join(unknown)}. "
                f"Use any of: {', '.join(HIDEABLE_TOPICS)}."
            )
        # Kept in the catalogue's order, once each, whatever order they came in.
        return [topic for topic in HIDEABLE_TOPICS if topic in set(value)]


class SuggestedPersonSerializer(serializers.Serializer):
    """Somebody the reader might want to follow, and why.

    `reason` is a plain-string code -- engaged, mutual, similar, discipline,
    new_creator or popular -- and `label` the sentence to show.
    """

    person = PublicRepbaseUserSerializer(read_only=True)
    reason = serializers.CharField(read_only=True)
    label = serializers.CharField(read_only=True)


class CreatePostSerializer(serializers.Serializer):
    """What to post, and who may see it.

    A reference and nothing else. The server reads the source itself and builds
    the snapshot from it, so no client can decide what a post says it did —
    accepting the content here would be accepting a five-hundred-kilogram squat
    from anyone who could type one.

    A `media` post references nothing: it is a photo or a clip and a caption,
    and since it carries no snapshot it makes no claim to check.
    """

    #: The three kinds made from something of the author's, and `media`, made
    #: from a photo or a clip alone. `repost` is not among them: a repost is
    #: made by `posts/{id}/repost/` from somebody else's post and has no
    #: source of its own. Accepting it here sent the id down the planner
    #: branch of `source_for`, built a repost pointing at nothing, and then
    #: failed with a 500 reading it back.
    kind = serializers.ChoiceField(
        choices=[
            choice for choice in Post.Kind.choices
            if choice[0] != Post.Kind.REPOST
        ]
    )
    #: Required for a workout, meal or planner post and refused on a media
    #: one, which is made from nothing recorded. Checked in `validate`, where
    #: both fields are known.
    source_id = serializers.IntegerField(
        min_value=1,
        required=False,
        help_text=(
            "The workout session, meal or planner entry to post. Required for "
            "those kinds; leave it out of a media post."
        ),
    )
    caption = serializers.CharField(
        max_length=300,
        required=False,
        allow_blank=True,
        default="",
    )
    #: Defaults to showing them. Somebody who says nothing has posted a
    #: workout, and a workout without its numbers is the unusual case.
    shows_weights = serializers.BooleanField(required=False, default=True)
    visibility = serializers.ChoiceField(
        choices=Post.Visibility.choices,
        required=False,
        default=Post.Visibility.PUBLIC,
    )
    #: An optional photo, sent the way a profile photo is: base64 in JSON,
    #: so the generated client still needs no multipart path.
    #:
    #: Carried on the create rather than uploaded afterwards. A post is made
    #: once, and a second request to attach the photo can fail on its own,
    #: which would publish a post without the picture its caption is about.
    content_type = serializers.ChoiceField(
        choices=sorted(ALLOWED_PHOTO_TYPES),
        required=False,
    )
    image_base64 = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="The image bytes, base64 encoded, without a data: prefix.",
    )
    #: How the meal was made. Ignored for any other kind of post.
    #:
    #: Written by the author rather than copied from the meal, because a meal
    #: is a list of foods and a recipe is what somebody did with them. Kept on
    #: the snapshot with the rest, so editing the meal later cannot rewrite
    #: what people already read.
    cooking_instructions = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=4000,
        help_text=(
            "How the meal was made, for a meal post. Ignored for other kinds."
        ),
    )
    #: Whether a clip will be uploaded to this post next, through
    #: `posts/{id}/video/`. A clip cannot travel in this JSON, so a media post
    #: without a photo says here that one is coming; without either it would
    #: be a caption with nothing to show, and is refused. Ignored for the
    #: other kinds, which have their snapshot to show while a clip is added.
    expects_video = serializers.BooleanField(
        required=False,
        default=False,
        help_text=(
            "True when a clip will be uploaded to this post next. Required "
            "for a media post without a photo, which stays visible only to "
            "its author until the clip is ready to watch."
        ),
    )

    #: The post this one answers, making it a "Your take". Any kind but a
    #: planner entry can be one; it is still that kind, with its own caption,
    #: media and snapshot, and older apps draw it as such. Resolved and
    #: refused by `publication.take_source_for`, for the reason `source_id`
    #: is resolved in the view.
    source_post_id = serializers.IntegerField(
        min_value=1,
        max_value=MAX_ID,
        required=False,
        help_text=(
            "The post this is a take of. It must be one you can see, that "
            "everybody can see, and whose author allows takes. A repost's id "
            "stands for the post it passes on."
        ),
    )
    #: The sound the clip is set to: somebody's that may be reused, or the
    #: author's own. Resolved by `publication.sound_for`.
    sound_id = serializers.IntegerField(
        min_value=1,
        max_value=MAX_ID,
        required=False,
        help_text="A sound to set this post's clip to, if it uses one.",
    )
    #: Who may post a take of this.
    reuse_permission = serializers.ChoiceField(
        choices=Post.Reuse.choices,
        required=False,
        default=Post.Reuse.EVERYONE,
    )
    language = serializers.CharField(
        max_length=16,
        required=False,
        allow_blank=True,
        help_text="The language the caption is written in, as a tag such as en or pt-BR.",
    )
    #: Plain strings checked here rather than an enum in the contract, so a
    #: topic added later is not a value an older app cannot send.
    topics = serializers.ListField(
        child=serializers.CharField(max_length=40),
        required=False,
        allow_empty=True,
        max_length=20,
        help_text=(
            "What the post is about: up to five codes for a type of training "
            "(type:running) or a discipline (discipline:powerlifting)."
        ),
    )

    def validate_caption(self, value):
        return value.strip()

    def validate_cooking_instructions(self, value):
        return value.strip()

    #: An optional prompt this post answers, one of `GET /social/prompts/`.
    prompt = serializers.CharField(max_length=24, required=False, allow_blank=True)

    def validate_language(self, value):
        return checked_language(value)

    def validate_topics(self, value):
        return checked_post_topics(value)

    def validate_prompt(self, value):
        return checked_post_prompt(value)

    def validate(self, attrs):
        if attrs.get("source_post_id") is not None and attrs["kind"] == Post.Kind.PLANNER:
            raise serializers.ValidationError(
                {"source_post_id": "A planner post cannot be a take. Post a photo, video, workout or recipe."}
            )
        # Whether there is a source to resolve, but not the resolving: see the
        # note below on source_id.
        if attrs["kind"] == Post.Kind.MEDIA:
            if attrs.get("source_id") is not None:
                raise serializers.ValidationError({
                    "source_id": (
                        "A photo or video post is not made from a workout, "
                        "meal or planner entry. Post it as that kind instead."
                    )
                })
        elif attrs.get("source_id") is None:
            raise serializers.ValidationError(
                {"source_id": "This field is required."}
            )

        raw = attrs.get("image_base64") or ""
        if not raw:
            attrs.pop("image_base64", None)
            attrs.pop("content_type", None)
            if attrs["kind"] == Post.Kind.MEDIA and not attrs.get("expects_video"):
                raise serializers.ValidationError(
                    {"image_base64": "Add a photo or a video to post."}
                )
            return attrs
        if not attrs.get("content_type"):
            raise serializers.ValidationError(
                {"content_type": "Required when sending an image."}
            )
        attrs["decoded_image"] = decode_uploaded_image(raw)
        attrs["image_extension"] = verify_is_an_image(attrs["decoded_image"])
        return attrs

    # There is deliberately no `validate` resolving `source_id` here. Which
    # table the id belongs to depends on `kind`, so the lookup has to happen
    # after both fields are known - and the view has to load that row anyway,
    # with its sets or foods prefetched, to build the snapshot from it. Doing it
    # here as well would read the row twice and leave the refusals in one of the
    # two places unreachable. `views.source_for` is the single place that
    # resolves a source and the single place that refuses one.


def checked_language(value):
    from .publication import normalised_language

    try:
        return normalised_language(value)
    except ValueError as error:
        raise serializers.ValidationError(str(error)) from None


def checked_post_topics(value):
    from .publication import checked_topics

    try:
        return checked_topics(value)
    except ValueError as error:
        raise serializers.ValidationError(str(error)) from None


def checked_post_prompt(value):
    from .publication import checked_prompt

    try:
        return checked_prompt(value)
    except ValueError as error:
        raise serializers.ValidationError(str(error)) from None


class PromptSerializer(serializers.Serializer):
    """A prompt a post can answer, by its code and the words to show."""

    code = serializers.CharField(read_only=True)
    label = serializers.CharField(read_only=True)


class SoundSerializer(serializers.ModelSerializer):
    """A sound, as anybody who may use or hear it reads it."""

    owner = CreditedPersonSerializer(read_only=True)
    reuse_permission = serializers.CharField(read_only=True)
    origin_post_id = serializers.IntegerField(read_only=True, allow_null=True)
    #: The prepared audio, signed like every other media link. Null until it
    #: has been extracted, which happens shortly after the sound is made.
    audio_url = serializers.SerializerMethodField()
    #: How many posts anybody could see are set to it.
    use_count = serializers.SerializerMethodField()
    viewer_is_owner = serializers.SerializerMethodField()
    viewer_can_use = serializers.SerializerMethodField()

    class Meta:
        model = Sound
        fields = [
            "id", "title", "owner", "duration_ms", "reuse_permission", "origin_post_id",
            "audio_url", "use_count", "viewer_is_owner", "viewer_can_use", "created_at",
        ]
        read_only_fields = fields

    def _viewer(self):
        return getattr(getattr(self.context.get("request"), "user", None), "repbase_profile", None)

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_audio_url(self, sound):
        if not sound.audio_key:
            return None
        from .media import signed_media_path

        request = self.context.get("request")
        path = signed_media_path(sound.audio_key)
        return request.build_absolute_uri(path) if request else path

    @extend_schema_field(serializers.IntegerField())
    def get_use_count(self, sound):
        return int(getattr(sound, "use_total", 0) or 0)

    @extend_schema_field(serializers.BooleanField())
    def get_viewer_is_owner(self, sound):
        viewer = self._viewer()
        return viewer is not None and sound.owner_id == viewer.pk

    @extend_schema_field(serializers.BooleanField())
    def get_viewer_can_use(self, sound):
        from .publication import may_reuse

        viewer = self._viewer()
        if viewer is None:
            return False
        return may_reuse(
            viewer, sound.owner_id, sound.reuse_permission,
            lambda: sound.owner_id in PublicRepbaseUserSerializer(context=self.context)._followed_profile_ids,
        )


class PublishSoundSerializer(serializers.Serializer):
    """What an author says when they make a post's audio a sound."""

    title = serializers.CharField(max_length=120, required=False, allow_blank=True, default="")
    reuse_permission = serializers.ChoiceField(
        choices=Post.Reuse.choices, required=False, default=Post.Reuse.EVERYONE
    )

    def validate_title(self, value):
        value = value.strip()
        if value:
            check_public_content({"title": value}, request=self.context.get("request"))
        return value


class CreateSoundSerializer(PublishSoundSerializer):
    #: The post whose audio it is. One of the author's own.
    post = serializers.IntegerField(min_value=1, max_value=MAX_ID)


class UpdateSoundSerializer(PublishSoundSerializer):
    title = serializers.CharField(max_length=120, required=False, allow_blank=False)
    reuse_permission = serializers.ChoiceField(choices=Post.Reuse.choices, required=False)


class UpdatePostSerializer(serializers.ModelSerializer):
    """What about a post can still change: its words, and who it is for.

    The snapshot is not among them. It is the record of what happened, and one
    that could be edited into a different workout after people had read it would
    be worth nothing as a record. Nor is what it is a take of, or its sound:
    those are what it was published as.

    Closing a post to takes stops new ones. The takes already made of it are
    their authors' own posts and stay.
    """

    visibility = serializers.ChoiceField(
        choices=Post.Visibility.choices,
        required=False,
    )
    reuse_permission = serializers.ChoiceField(
        choices=Post.Reuse.choices,
        required=False,
    )
    language = serializers.CharField(max_length=16, required=False, allow_blank=True)
    topics = serializers.ListField(
        child=serializers.CharField(max_length=40),
        required=False,
        allow_empty=True,
        max_length=20,
    )

    prompt = serializers.CharField(max_length=24, required=False, allow_blank=True)

    class Meta:
        model = Post
        fields = ["caption", "visibility", "reuse_permission", "language", "topics", "prompt"]

    def validate_prompt(self, value):
        return checked_post_prompt(value)

    def validate_caption(self, value):
        check_public_content({'caption': value}, request=self.context.get("request"))
        return value.strip()

    def validate_language(self, value):
        return checked_language(value)

    def validate_topics(self, value):
        return checked_post_topics(value)


class UnreadCountSerializer(serializers.Serializer):
    """How many notifications are still unseen."""

    unread = serializers.IntegerField(read_only=True)


class NotificationPostPreviewSerializer(serializers.Serializer):
    """Small, recipient-authorized context, never a second full post payload."""

    id = serializers.IntegerField(read_only=True)
    kind = serializers.CharField(read_only=True)
    title = serializers.CharField(read_only=True)
    thumbnail_url = serializers.CharField(read_only=True, allow_null=True)
    # Plain strings keep new media types compatible with older generated clients.
    media_kind = serializers.CharField(read_only=True)


class NotificationReadSerializer(serializers.Serializer):
    ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1),
        required=False,
        allow_empty=True,
        max_length=500,
        help_text=(
            "Mark only these notification IDs as read. An empty list changes nothing. "
            "Omit the body/ids for legacy mark-all behavior."
        ),
    )

    def validate(self, attrs):
        # A misspelled field must not accidentally become legacy mark-all.
        if set(self.initial_data) - {"ids"}:
            raise serializers.ValidationError("Only ids may be supplied.")
        return attrs


class NotificationSerializer(serializers.ModelSerializer):
    """One line of the notifications page.

    Flattened rather than nested. Every row names a person and sometimes a
    post, and a page of them should not cost a nested serializer per row for
    fields that are three strings and a URL.
    """

    actor_id = serializers.IntegerField(source="actor.id", read_only=True)
    actor_username = serializers.CharField(
        source="actor.user.username", read_only=True
    )
    actor_first_name = serializers.CharField(
        source="actor.user.first_name", read_only=True
    )
    actor_last_name = serializers.CharField(
        source="actor.user.last_name", read_only=True
    )
    actor_photo_url = serializers.SerializerMethodField()
    #: What was said, on the kinds where something was. Null elsewhere rather
    #: than an empty string, so "no comment" and "an empty comment" stay
    #: different things.
    comment_body = serializers.CharField(
        source="comment.body", read_only=True, allow_null=True, default=None
    )
    is_read = serializers.SerializerMethodField()
    message = serializers.SerializerMethodField()
    post_preview = serializers.SerializerMethodField(required=False)
    supports_scoped_read = serializers.SerializerMethodField(required=False)

    @extend_schema_field(serializers.BooleanField())
    def get_supports_scoped_read(self, notification):
        # Older backends ignore the body of read/ and mark every row. Clients
        # must see this capability before sending the selective-read payload.
        return True

    @extend_schema_field(NotificationPostPreviewSerializer(allow_null=True))
    def get_post_preview(self, notification):
        if notification.kind == Notification.Kind.MODERATION_REJECTED:
            return None
        # The list view supplies only posts that passed recipient visibility
        # checks in one bounded query. Standalone serialization fails closed;
        # never fall back to an unguarded post relation or a query per row.
        post = self.context.get("notification_preview_posts", {}).get(notification.post_id)
        if post is None:
            return None
        source = post.repost_of if post.kind == Post.Kind.REPOST else post
        if source is None:
            return None
        snapshot = getattr(source, {
            Post.Kind.WORKOUT: "workout", Post.Kind.MEAL: "meal",
            Post.Kind.PLANNER: "planner",
        }.get(source.kind, ""), None)
        title = source.caption.strip() or getattr(snapshot, "title", "") or getattr(snapshot, "name", "")
        video = getattr(source, "video", None)
        request = self.context.get("request")
        if video is not None:
            media_kind = "video"
            thumbnail = PostVideoSerializer(context=self.context).get_thumbnail_url(video)
        else:
            media_kind = "photo" if source.image or source.feed_image else "none"
            thumbnail = feed_image_url_for(source, request)
        return NotificationPostPreviewSerializer({
            "id": post.id,
            "kind": source.kind,
            "title": title[:120],
            "thumbnail_url": thumbnail,
            "media_kind": media_kind,
        }).data

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_message(self, notification):
        if notification.kind == Notification.Kind.MODERATION_REJECTED:
            return 'Your post was not published after review because it did not meet our content policy.'
        return None

    class Meta:
        model = Notification
        fields = [
            "id",
            "kind",
            "actor_id",
            "actor_username",
            "actor_first_name",
            "actor_last_name",
            "actor_photo_url",
            "post",
            "comment_body",
            "is_read",
            "message",
            "created_at",
            "post_preview",
            "supports_scoped_read",
        ]

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_actor_photo_url(self, notification):
        return profile_photo_url_for(
            notification.actor, self.context.get("request")
        )

    @extend_schema_field(serializers.BooleanField())
    def get_is_read(self, notification):
        return notification.read_at is not None


class FollowRequestSerializer(serializers.ModelSerializer):
    """A pending request, described by whoever is asking.

    The requester rather than the target: this list is only ever read by the
    person being asked, and they know who they are.
    """

    requester_id = serializers.IntegerField(source="requester.id", read_only=True)
    username = serializers.CharField(
        source="requester.user.username", read_only=True
    )
    first_name = serializers.CharField(
        source="requester.user.first_name", read_only=True
    )
    last_name = serializers.CharField(
        source="requester.user.last_name", read_only=True
    )
    profile_photo_url = serializers.SerializerMethodField()

    class Meta:
        model = FollowRequest
        fields = [
            "id",
            "requester_id",
            "username",
            "first_name",
            "last_name",
            "profile_photo_url",
            "created_at",
        ]

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_profile_photo_url(self, request_row):
        return profile_photo_url_for(
            request_row.requester, self.context.get("request")
        )


class BlockSerializer(serializers.ModelSerializer):
    """One person the requester has blocked.

    `blocked_user` is nested beside the plain id because the only screen that
    reads this list is a list of people, and a page of bare ids would be a
    profile fetch each. The id stays because that is what a client sends back to
    lift the block.
    """

    blocker = serializers.PrimaryKeyRelatedField(read_only=True)
    blocked = serializers.PrimaryKeyRelatedField(queryset=RepbaseUser.objects.all())
    blocked_user = PublicRepbaseUserSerializer(source="blocked", read_only=True)

    class Meta:
        model = Block
        fields = ["id", "blocker", "blocked", "blocked_user", "created_at"]
        read_only_fields = ["id", "blocker", "blocked_user", "created_at"]

    def validate_blocked(self, value):
        if value.id == self.context["request"].user.repbase_profile.id:
            raise serializers.ValidationError("You cannot block yourself.")
        return value

    def validate(self, attrs):
        # Pre-checked so a second tap on Block is a 400 naming the field, rather
        # than the unique constraint surfacing as an unhandled 500.
        blocker = self.context["request"].user.repbase_profile
        if Block.objects.filter(blocker=blocker, blocked=attrs["blocked"]).exists():
            raise serializers.ValidationError(
                {"blocked": "You have already blocked this person."}
            )
        return attrs


class DailyStepCountSerializer(serializers.ModelSerializer):
    owner = serializers.PrimaryKeyRelatedField(read_only=True)

    class Meta:
        model = DailyStepCount
        fields = ["id", "owner", "day", "steps", "created_at", "updated_at"]
        read_only_fields = ["id", "owner", "created_at", "updated_at"]


class DailyStepCountEntrySerializer(serializers.Serializer):
    """One day of steps on its way in from the device."""

    day = serializers.DateField()
    steps = serializers.IntegerField(min_value=0, max_value=1_000_000)


class DailyStepCountRecordSerializer(serializers.Serializer):
    """A batch of days.

    The device sends several at once because Health can backfill: a watch
    synced after a day offline changes yesterday's total, not only today's.
    Sending one day at a time would leave those corrections behind.
    """

    #: Each day is an upsert in one transaction, so the batch is bounded:
    #: the app sends a week, and a year is more than any backfill needs.
    days = DailyStepCountEntrySerializer(many=True, allow_empty=True, max_length=400)


class GearSerializer(serializers.ModelSerializer):
    owner = serializers.PrimaryKeyRelatedField(read_only=True)
    #: Everything on it, including whatever it arrived with. Annotated onto the
    #: queryset so a list of ten shoes is one query rather than eleven.
    total_distance_km = serializers.SerializerMethodField()
    session_count = serializers.SerializerMethodField()
    #: When this was last trained in, so a client can preselect what
    #: the user reached for most recently instead of asking again.
    last_used_at = serializers.DateTimeField(read_only=True, allow_null=True)
    is_retired = serializers.BooleanField(read_only=True)

    class Meta:
        model = Gear
        fields = [
            "id",
            "owner",
            "kind",
            "name",
            "brand",
            "notes",
            "initial_distance_km",
            "retire_at_km",
            "is_default",
            "retired_at",
            "is_retired",
            "total_distance_km",
            "session_count",
            "last_used_at",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "owner",
            "is_retired",
            "total_distance_km",
            "session_count",
            "last_used_at",
            "created_at",
            "updated_at",
        ]

    def get_total_distance_km(self, obj) -> float:
        recorded = getattr(obj, "recorded_distance_total", None) or 0
        return float(obj.initial_distance_km) + float(recorded)

    def get_session_count(self, obj) -> int:
        return getattr(obj, "recorded_session_count", 0)


class TrainingStatsSerializer(serializers.Serializer):
    """The training record, counted once on the server.

    Every figure here used to be worked out on the device, which meant paging
    the whole session history to the phone on every visit to the dashboard so
    it could reduce it. The numbers are a property of the history, and the
    history lives here.
    """

    total_workouts = serializers.IntegerField()
    completed_this_week = serializers.IntegerField()
    completed_this_month = serializers.IntegerField()
    current_streak_weeks = serializers.IntegerField()
    best_streak_weeks = serializers.IntegerField()
    #: Oldest first, six entries, ending with the week containing `today`.
    six_week_counts = serializers.ListField(child=serializers.IntegerField())
    #: Scheduled workouts in the week containing `today`.
    weekly_goal = serializers.IntegerField()


class WorkoutCycleSlotSerializer(serializers.ModelSerializer):
    #: "Rest", rather than no key at all. Sourced from ``workout.name`` this
    #: hit a None partway down the chain, and DRF answers that by dropping the
    #: field -- so the contract promised a string the response did not carry,
    #: and every rotation with a rest day failed to decode on the client.
    workout_name = serializers.SerializerMethodField()
    is_rest = serializers.BooleanField(read_only=True)

    def get_workout_name(self, slot) -> str:
        return slot.workout.name if slot.workout_id else "Rest"

    class Meta:
        model = WorkoutCycleSlot
        fields = ["id", "position", "workout", "workout_name", "is_rest"]
        read_only_fields = ["id", "workout_name", "is_rest"]


class WorkoutCycleSerializer(serializers.ModelSerializer):
    owner = serializers.PrimaryKeyRelatedField(read_only=True)
    slots = WorkoutCycleSlotSerializer(many=True)
    is_active = serializers.BooleanField(read_only=True)
    #: Where the rotation is today, counting from one. The device should not
    #: be doing this arithmetic: two clients disagreeing about which day of
    #: the split it is would be worse than not showing it.
    current_position = serializers.SerializerMethodField()
    current_workout_name = serializers.SerializerMethodField()
    next_workout_name = serializers.SerializerMethodField()
    next_workout_date = serializers.SerializerMethodField()

    class Meta:
        model = WorkoutCycle
        fields = [
            "id",
            "owner",
            "name",
            "length",
            "anchor_date",
            "stop_conflicting_repeats",
            "effective_from",
            "effective_until",
            "is_active",
            "slots",
            "current_position",
            "current_workout_name",
            "next_workout_name",
            "next_workout_date",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "owner",
            "effective_from",
            "effective_until",
            "is_active",
            "current_position",
            "current_workout_name",
            "next_workout_name",
            "next_workout_date",
            "created_at",
            "updated_at",
        ]

    def _validate_positions(self, attrs):
        """One slot per position, each inside the rotation.

        Was a second method named `validate`, which the one below replaced:
        Python keeps the later of two definitions, so none of this ran.
        """
        length = attrs.get("length", getattr(self.instance, "length", None))
        slots = attrs.get("slots")
        if slots is not None and length is not None:
            positions = [slot["position"] for slot in slots]
            if len(set(positions)) != len(positions):
                raise serializers.ValidationError(
                    {"slots": "Two slots cannot share a position."}
                )
            if any(position < 1 or position > length for position in positions):
                raise serializers.ValidationError(
                    {"slots": f"Positions must be between 1 and {length}."}
                )
        return attrs

    def validate_slots(self, value):
        owner = self.context["request"].user.repbase_profile
        for slot in value:
            workout = slot.get("workout")
            if workout is None:
                continue
            if workout.owner_id != owner.id:
                raise serializers.ValidationError(
                    "That workout does not belong to this user."
                )
        return value

    def validate(self, attrs):
        attrs = self._validate_positions(super().validate(attrs))
        owner = self.context["request"].user.repbase_profile

        # A workout driven by both a weekly repeat and a rotation would have
        # two generators writing the same dates, each undoing the other's idea
        # of the plan. So one of them has to go -- and rather than refusing and
        # leaving the user to find the weekly repeat themselves, the app can
        # ask, and send `stop_conflicting_repeats` when they say yes.
        slots = attrs.get("slots")
        if slots is None:
            return attrs

        clashing = WorkoutRecurrence.objects.filter(
            owner=owner,
            workout__in=[
                slot["workout"] for slot in slots if slot.get("workout") is not None
            ],
            effective_until__isnull=True,
        ).select_related("workout")

        if clashing and not attrs.get("stop_conflicting_repeats"):
            names = sorted({rule.workout.name for rule in clashing})
            joined = names[0] if len(names) == 1 else ", ".join(names)
            raise serializers.ValidationError(
                {
                    "slots": (
                        f"{joined} already repeats weekly. Stop the weekly "
                        "repeat before putting it in a rotation."
                    ),
                    # Named so the app can offer to stop them rather than
                    # making somebody go and find them.
                    "conflicting_workouts": names,
                }
            )

        # Carried to create/update, which closes them inside the same
        # transaction that writes the rotation. Stopping them here would end
        # somebody's weekly repeat for a rotation that then failed to save.
        self._repeats_to_stop = list(clashing)
        return attrs

    #: Write-only. Says the user has been asked and agreed, so the weekly
    #: repeats standing in the way may be closed as part of this save.
    stop_conflicting_repeats = serializers.BooleanField(
        write_only=True, required=False, default=False
    )

    def _stop_clashing_repeats(self, owner):
        """Ends the weekly repeats this rotation is replacing.

        Closed rather than deleted, the same as stopping one by hand: weeks
        already trained keep resolving through whatever was planned then.
        """
        for rule in getattr(self, "_repeats_to_stop", []):
            rule.effective_until = today_for(owner)
            rule.save(update_fields=["effective_until", "updated_at"])

    def _write_slots(self, cycle, slots):
        cycle.slots.all().delete()
        WorkoutCycleSlot.objects.bulk_create(
            [
                WorkoutCycleSlot(
                    cycle=cycle,
                    position=slot["position"],
                    workout=slot.get("workout"),
                )
                for slot in slots
            ]
        )

    def create(self, validated_data):
        slots = validated_data.pop("slots", [])
        validated_data.pop("stop_conflicting_repeats", None)
        cycle = WorkoutCycle.objects.create(**validated_data)
        self._stop_clashing_repeats(cycle.owner)
        self._write_slots(cycle, slots)
        return cycle

    def update(self, instance, validated_data):
        slots = validated_data.pop("slots", None)
        validated_data.pop("stop_conflicting_repeats", None)
        self._stop_clashing_repeats(instance.owner)
        for field, value in validated_data.items():
            setattr(instance, field, value)
        instance.save()
        if slots is not None:
            self._write_slots(instance, slots)
        return instance

    def _today(self, cycle):
        # The rotation owner's day, not the server's. "Day 3 of 8" advancing
        # early every evening was this: UTC rolls over at seven in US Central.
        #
        # The cycle is required rather than optional so that no caller can
        # quietly fall back to the server's clock again.
        return today_for(cycle.owner)

    def get_current_position(self, cycle) -> int:
        return cycle.position(self._today(cycle))

    def get_current_workout_name(self, cycle) -> str:
        slot = cycle.slot(self._today(cycle))
        if slot is None or slot.workout is None:
            return "Rest"
        return slot.workout.name

    def _next(self, cycle):
        """The next day of the rotation that is a workout rather than a rest."""
        today = self._today(cycle)
        for offset in range(0, cycle.length + 1):
            day = today + timedelta(days=offset)
            slot = cycle.slot(day)
            if slot is not None and slot.workout is not None:
                return day, slot.workout.name
        return None, None

    def get_next_workout_name(self, cycle) -> str:
        return self._next(cycle)[1] or ""

    def get_next_workout_date(self, cycle) -> str:
        day = self._next(cycle)[0]
        return day.isoformat() if day else ""


class CyclePlanAheadSerializer(serializers.Serializer):
    """How far forward to write schedule rows."""

    through = serializers.DateField()


class ClearScheduleResultSerializer(serializers.Serializer):
    """How many planned days were cleared."""

    cleared = serializers.IntegerField(read_only=True)


class CycleActivateSerializer(serializers.Serializer):
    """When the new rotation takes over.

    Optional, and today when it is left out. A date in the future is the point
    of it: the rotation you are on keeps running right up to that day, so
    switching is something you plan rather than something that happens to next
    week the moment you tap.
    """

    start_on = serializers.DateField(required=False)


class CycleShiftSerializer(serializers.Serializer):
    """How many days to push the rest of the rotation back."""

    days = serializers.IntegerField(min_value=1, max_value=31)


class CycleShiftResultSerializer(serializers.Serializer):
    """What the shift did, counted."""

    cycle = WorkoutCycleSerializer()
    days_shifted = serializers.IntegerField()
    removed = serializers.IntegerField()
    scheduled = serializers.IntegerField()
    kept = serializers.IntegerField()


class PersonalizationSerializer(serializers.ModelSerializer):
    """The three answers, as the app already spells them.

    The list is checked for shape but not for membership: it holds whatever
    the app currently offers, and a choice retired from the app should not turn
    an existing account into a validation error on read.
    """

    training_types = serializers.ListField(
        child=serializers.CharField(max_length=60),
        required=False,
        allow_empty=True,
        max_length=20,
    )

    class Meta:
        model = Personalization
        fields = (
            "training_types",
            "weekly_target",
            "emphasis",
        )

    def validate_weekly_target(self, value):
        # A week has seven days. Nought is a person who has not decided yet.
        if not 0 <= value <= 7:
            raise serializers.ValidationError(
                "A weekly target is between 0 and 7 sessions."
            )
        return value


class FoodDiscoveryResultSerializer(serializers.Serializer):
    """A search candidate, not nutrition and never a loggable food entry.

    Resolve source_id through food/search with barcode:<GTIN> before showing
    portions or saving. The search index does not preserve a reliable basis.
    """

    source_id = serializers.CharField()
    name = serializers.CharField()
    brand = serializers.CharField(allow_blank=True)


class FoodSearchResultSerializer(FoodMetadataSerializerMixin, serializers.Serializer):
    """One food from the public catalogue, in the shape the app logs.

    Deliberately the same four figures a FoodEntry holds, and nothing else the
    app would have to learn. Nutrition is carried as a string for the same
    reason every other nutrition figure here is: a calorie count that travels
    as a JSON number comes back from some parsers as 232.99999999999997.
    """

    optional_response_fields = ("reference_quantity", "reference_unit", "nutrients")

    source_id = serializers.CharField()
    name = serializers.CharField()
    brand = serializers.CharField(allow_blank=True)
    #: What the figures below are for -- "1 slice (28 g)", or "100 g".
    serving_description = serializers.CharField()
    calories = serializers.DecimalField(max_digits=8, decimal_places=2)
    protein_grams = serializers.DecimalField(max_digits=8, decimal_places=2)
    carbohydrate_grams = serializers.DecimalField(max_digits=8, decimal_places=2)
    fat_grams = serializers.DecimalField(max_digits=8, decimal_places=2)


class PasswordResetRequestSerializer(serializers.Serializer):
    """Asking for a code.

    Takes an email and nothing else, and the view answers the same way
    whether or not an account has it. Telling an unauthenticated caller which
    addresses are registered turns this into a way to enumerate the userbase.
    """

    email = serializers.EmailField()


class PasswordResetConfirmSerializer(serializers.Serializer):
    """Spending a code on a new password.

    The email comes back with it so the code is only ever checked against the
    account it was issued for; a code good for whoever happens to present it
    would be a six digit skeleton key.
    """

    email = serializers.EmailField()
    code = serializers.CharField(min_length=6, max_length=6)
    new_password = serializers.CharField(
        write_only=True, min_length=8, max_length=MAX_NEW_PASSWORD_LENGTH
    )

    def validate_new_password(self, value):
        # The same rules registration applies. A reset is not a way around
        # the password policy.
        password_validation.validate_password(value)
        return value
