"""Private, pull-based conversations between current mutual followers."""
from django.db import transaction
from django.db.models import Case, Exists, F, Max, OuterRef, Q, When
from django.utils import timezone
from django.utils.cache import patch_vary_headers
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import Block, DirectMessage, DirectMessageReport, Follow, RepbaseUser


PAGE = 30
MAX_ID = 2**63 - 1


class InboxCursorSerializer(serializers.Serializer):
    before = serializers.IntegerField(min_value=1, max_value=MAX_ID, required=False)


class ThreadCursorSerializer(InboxCursorSerializer):
    after = serializers.IntegerField(min_value=1, max_value=MAX_ID, required=False)

    def validate(self, attrs):
        if len(attrs) > 1:
            raise ValidationError("Use one cursor at a time.")
        return attrs


class DirectTextSerializer(serializers.Serializer):
    client_id = serializers.UUIDField()
    body = serializers.CharField(max_length=1000)


class DirectReceiptSerializer(serializers.Serializer):
    through = serializers.IntegerField(min_value=1, max_value=MAX_ID)


class ChatLineSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    sender_id = serializers.IntegerField()
    body = serializers.CharField()
    created_at = serializers.DateTimeField()


class ChatPageSerializer(serializers.Serializer):
    results = ChatLineSerializer(many=True)
    has_more = serializers.BooleanField()


class InboxEntrySerializer(serializers.Serializer):
    peer_id = serializers.IntegerField()
    username = serializers.CharField()
    latest = ChatLineSerializer()
    unread = serializers.BooleanField()


class DirectInboxSerializer(serializers.Serializer):
    results = InboxEntrySerializer(many=True)
    has_more = serializers.BooleanField()


def contacts(viewer):
    outbound = Follow.objects.filter(follower=viewer, following=OuterRef("pk"))
    inbound = Follow.objects.filter(following=viewer, follower=OuterRef("pk"))
    blocked = Block.objects.filter(
        Q(blocker=viewer, blocked=OuterRef("pk")) | Q(blocked=viewer, blocker=OuterRef("pk"))
    )
    return RepbaseUser.objects.exclude(pk=viewer.pk).filter(
        Exists(outbound), Exists(inbound), ~Exists(blocked), user__is_active=True
    )


def between(viewer, peer):
    return DirectMessage.objects.filter(Q(sender=viewer, recipient=peer) | Q(sender=peer, recipient=viewer))


class PrivateChatView(APIView):
    permission_classes = [IsAuthenticated]

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "private, no-store"
        patch_vary_headers(response, ("Authorization", "Cookie"))
        return response

    def viewer(self):
        try:
            return self.request.user.repbase_profile
        except RepbaseUser.DoesNotExist:
            raise NotFound()

    def participants(self, peer_id):
        viewer = self.viewer()
        if peer_id > MAX_ID or not contacts(viewer).filter(pk=peer_id).exists():
            raise NotFound()
        return viewer, peer_id


class InboxView(PrivateChatView):
    @extend_schema(operation_id="directInbox", parameters=[InboxCursorSerializer], responses=DirectInboxSerializer)
    def get(self, request):
        viewer = self.viewer()
        cursor = InboxCursorSerializer(data=request.query_params)
        cursor.is_valid(raise_exception=True)
        # Limit *after* grouping so a long chat cannot fill an entire page.
        # Fetch bodies and handles only for the current page.
        rows = DirectMessage.objects.filter(Q(sender=viewer) | Q(recipient=viewer)).annotate(
            peer=Case(When(sender=viewer, then=F("recipient_id")), default=F("sender_id"))
        ).filter(peer__in=contacts(viewer).order_by().values("pk")).values("peer").annotate(latest=Max("id"))
        if before := cursor.validated_data.get("before"):
            rows = rows.filter(latest__lt=before)
        ids = list(rows.order_by("-latest").values_list("latest", flat=True)[:PAGE + 1])
        unread = DirectMessage.objects.filter(recipient=viewer, sender=OuterRef("peer"), read_at=None)
        messages = DirectMessage.objects.filter(pk__in=ids[:PAGE]).annotate(
            peer=Case(When(sender=viewer, then=F("recipient_id")), default=F("sender_id")),
            unread=Exists(unread),
        ).filter(peer__in=contacts(viewer).order_by().values("pk")).select_related(
            "sender__user", "recipient__user"
        ).only("id", "sender__user__username", "recipient__user__username", "body", "created_at").order_by("-id")
        results = [
            {"peer_id": row.peer, "username": (row.recipient if row.sender_id == viewer.pk else row.sender).username,
             "latest": row, "unread": row.unread}
            for row in messages
        ]
        return Response(DirectInboxSerializer({"results": results, "has_more": len(ids) > PAGE}).data)


class ThreadView(PrivateChatView):
    def get_throttles(self):
        self.throttle_scope = "direct_message" if self.request.method == "POST" else None
        return super().get_throttles()

    @extend_schema(operation_id="directHistory", parameters=[ThreadCursorSerializer], responses=ChatPageSerializer)
    def get(self, request, peer_id):
        viewer, peer = self.participants(peer_id)
        cursor = ThreadCursorSerializer(data=request.query_params)
        cursor.is_valid(raise_exception=True)
        rows = between(viewer, peer)
        after = cursor.validated_data.get("after")
        if before := cursor.validated_data.get("before"):
            rows = rows.filter(pk__lt=before)
        if after:
            rows = rows.filter(pk__gt=after)
        items = list(rows.order_by("pk" if after else "-pk")[:PAGE + 1])
        return Response(ChatPageSerializer({"results": items[:PAGE], "has_more": len(items) > PAGE}).data)

    @extend_schema(operation_id="directSend", request=DirectTextSerializer, responses={201: ChatLineSerializer})
    @transaction.atomic
    def post(self, request, peer_id):
        viewer, peer = self.participants(peer_id)
        # A simultaneous block removes both relationships. Lock them in
        # the same order in both directions before committing the send.
        edges = Follow.objects.select_for_update().filter(
            Q(follower=viewer, following_id=peer) | Q(follower_id=peer, following=viewer)
        ).order_by("pk").values_list("pk", flat=True)
        if len(list(edges)) != 2:
            raise NotFound()
        data = DirectTextSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        text = data.validated_data
        row, _ = DirectMessage.objects.get_or_create(
            sender=viewer, client_id=text["client_id"], defaults={"recipient_id": peer, "body": text["body"]}
        )
        if (row.recipient_id, row.body) != (peer, text["body"]):
            raise ValidationError("This message key has already been used.")
        return Response(ChatLineSerializer(row).data, status=201)


class MarkReadView(PrivateChatView):
    @extend_schema(operation_id="directRead", request=DirectReceiptSerializer, responses={204: None})
    def post(self, request, peer_id):
        viewer, peer = self.participants(peer_id)
        data = DirectReceiptSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        DirectMessage.objects.filter(sender_id=peer, recipient=viewer, read_at=None,
                                     pk__lte=data.validated_data["through"]).update(read_at=timezone.now())
        return Response(status=204)


class MessageReportView(PrivateChatView):
    throttle_scope = "message_report"

    @extend_schema(operation_id="directReport", request=None, responses={204: None})
    def post(self, request, message_id):
        # A recipient can report abuse even after blocking the sender.
        if message_id > MAX_ID:
            raise NotFound()
        try:
            row = DirectMessage.objects.get(pk=message_id, recipient=self.viewer())
        except DirectMessage.DoesNotExist:
            raise NotFound()
        DirectMessageReport.objects.get_or_create(message=row)
        return Response(status=204)
