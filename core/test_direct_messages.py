import uuid
from unittest import mock

from django.core.cache import cache
from rest_framework.test import APITestCase

from .fixtures_for_tests import FAST_PASSWORDS, make_account
from .models import Block, DirectMessage, DirectMessageReport, Follow

ROOT = "/api/v1/social/inbox/"


@FAST_PASSWORDS
class PrivateChatTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.a, cls.anna, cls.at = make_account("anna")
        cls.b, cls.ben, cls.bt = make_account("ben")
        cls.c, cls.cara, cls.ct = make_account("cara")
        for peer in (cls.ben, cls.cara):
            Follow.objects.create(follower=cls.anna, following=peer)
            Follow.objects.create(follower=peer, following=cls.anna)

    def login_as(self, token):
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")

    def setUp(self):
        cache.clear()
        self.login_as(self.at)
        self.url = f"{ROOT}{self.ben.id}/"

    def send(self, body="Leg day?", key=None, path=None, **extra):
        return self.client.post(path or self.url, {"body": body, "client_id": key or str(uuid.uuid4()), **extra},
                                format="json")

    def test_private_inbox_and_recipient_only_report(self):
        sent = self.send(sender_id=self.cara.pk, recipient_id=self.cara.pk)
        self.assertEqual(sent.status_code, 201, sent.data)
        self.assertEqual(sent.data["sender_id"], self.anna.pk)
        report = f"{ROOT}messages/{sent.data['id']}/report/"
        self.assertEqual(self.client.post(report).status_code, 404)
        self.login_as(self.ct)
        self.assertEqual(self.client.get(ROOT).data["results"], [])
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertEqual(self.client.get(f"{ROOT}{self.anna.pk}/").data["results"], [])
        self.assertEqual(self.client.post(report).status_code, 404)
        self.login_as(self.bt)
        inbox = self.client.get(ROOT)
        self.assertIn("no-store", inbox["Cache-Control"])
        self.assertIn("Authorization", inbox["Vary"])
        self.assertEqual(inbox.data["results"][0]["peer_id"], self.anna.pk)
        self.assertEqual(inbox.data["results"][0]["latest"]["body"], "Leg day?")
        self.assertTrue(inbox.data["results"][0]["unread"])
        self.assertEqual(self.client.post(report).status_code, 204)
        self.assertEqual(self.client.post(report).status_code, 204)
        self.assertEqual(DirectMessageReport.objects.count(), 1)
        self.client.credentials()
        self.assertEqual(self.client.get(ROOT).status_code, 401)
        self.assertEqual(self.send().status_code, 401)

    def test_recipient_can_report_after_block_without_restoring_history(self):
        sent = self.send()
        self.login_as(self.bt)
        self.assertEqual(self.client.post("/api/v1/social/blocks/", {"blocked": self.anna.pk}).status_code, 201)
        self.assertEqual(self.client.get(f"{ROOT}{self.anna.pk}/").status_code, 404)
        self.assertEqual(self.client.post(f"{ROOT}messages/{sent.data['id']}/report/").status_code, 204)
        self.assertEqual(DirectMessageReport.objects.get().message.sender_id, self.anna.pk)
        self.assertEqual(self.client.get(ROOT).data["results"], [])

    def test_send_limit_does_not_block_reading(self):
        for _ in range(30):
            self.assertEqual(self.send().status_code, 201)
        self.assertEqual(self.send().status_code, 429)
        self.assertEqual(self.client.get(self.url).status_code, 200)

    def test_access_revoked_on_block_unfollow_or_suspension(self):
        self.assertEqual(self.send().status_code, 201)
        def check_access():
            self.assertEqual(self.client.get(ROOT).data["results"], [])
            self.assertEqual(self.client.get(self.url).status_code, 404)
            self.assertEqual(self.send().status_code, 404)
            self.assertEqual(self.client.post(self.url + "read/", {"through": 1}).status_code, 404)
        for a, b in [(self.anna, self.ben), (self.ben, self.anna)]:
            block = Block.objects.create(blocker=a, blocked=b)
            check_access()
            block.delete()
            Follow.objects.filter(follower=a, following=b).delete()
            check_access()
            Follow.objects.create(follower=a, following=b)
        self.b.is_active = False
        self.b.save()
        check_access()
        self.assertEqual(DirectMessage.objects.count(), 1)

    def test_retries_are_scoped_and_do_not_duplicate_or_redirect_text(self):
        key = str(uuid.uuid4())
        first = self.send(key=key)
        self.assertEqual(self.send(key=key).data["id"], first.data["id"])
        self.assertEqual(self.send(body="Different", key=key).status_code, 400)
        self.assertEqual(self.send(path=f"{ROOT}{self.cara.pk}/", key=key).status_code, 400)
        self.assertEqual(self.send(path=f"{ROOT}{self.anna.pk}/").status_code, 404)
        self.assertEqual(self.send("   ").status_code, 400)
        self.assertEqual(self.send("x" * 1001).status_code, 400)
        self.assertEqual(DirectMessage.objects.count(), 1)

    @mock.patch("core.direct_messages.PAGE", 2)
    def test_cursor_pages_and_read_receipts_do_not_drop_new_messages(self):
        ids = [self.send(str(i)).data["id"] for i in range(5)]
        page = self.client.get(self.url).data
        self.assertTrue(page["has_more"])
        self.assertEqual([row["id"] for row in page["results"]], ids[4:2:-1])
        earlier = self.client.get(self.url, {"before": ids[3]}).data
        self.assertEqual([row["id"] for row in earlier["results"]], ids[2:0:-1])
        after = self.client.get(self.url, {"after": ids[1]}).data
        self.assertEqual([row["id"] for row in after["results"]], ids[2:4])
        self.assertTrue(after["has_more"])
        self.assertEqual(self.client.get(self.url, {"before": 1, "after": 2}).status_code, 400)
        self.assertEqual(self.client.get(self.url, {"before": 0}).status_code, 400)
        self.login_as(self.bt)
        read = f"{ROOT}{self.anna.pk}/read/"
        self.assertEqual(self.client.post(read, {"through": ids[3]}).status_code, 204)
        self.assertTrue(self.client.get(ROOT).data["results"][0]["unread"])
        self.assertEqual(self.client.post(read, {"through": ids[4]}).status_code, 204)
        self.assertFalse(self.client.get(ROOT).data["results"][0]["unread"])

    @mock.patch("core.direct_messages.PAGE", 1)
    def test_inbox_paginates_conversations_instead_of_messages(self):
        self.send("A")
        self.send("B", path=f"{ROOT}{self.cara.pk}/")
        self.send("C")
        page = self.client.get(ROOT).data
        self.assertTrue(page["has_more"])
        row = page["results"][0]
        self.assertEqual(row["peer_id"], self.ben.pk)
        self.assertEqual(row["latest"]["body"], "C")
        earlier = self.client.get(ROOT, {"before": row["latest"]["id"]}).data
        self.assertEqual([item["peer_id"] for item in earlier["results"]], [self.cara.pk])
        self.assertFalse(earlier["has_more"])
