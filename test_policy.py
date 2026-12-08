import unittest
from datetime import datetime, timedelta, timezone

from policy import Approval, Decision, Policy, Request, evaluate


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2030, 1, 5, 9, tzinfo=timezone.utc)
        self.start = self.now + timedelta(hours=1)
        self.end = self.start + timedelta(hours=1)
        self.request = Request("camera-request-01", self.start, self.end)
        self.policy = Policy("camera-v2", requires_training=True, requires_approval=True)

    def test_open_policy_allows_booking_without_training_or_approval(self):
        policy = Policy("open-v1", requires_training=False, requires_approval=False)
        self.assertEqual(evaluate(self.request, policy, now=self.now), Decision.READY_TO_BOOK)

    def test_training_must_cover_entire_slot(self):
        for cutoff in (None, self.end - timedelta(seconds=1)):
            with self.subTest(cutoff=cutoff):
                result = evaluate(self.request, self.policy, now=self.now, training_valid_until=cutoff)
                self.assertEqual(result, Decision.TRAINING_REQUIRED)

    def test_missing_or_unrelated_approval_requires_review(self):
        for approval in (None, Approval("another-request", self.policy.version)):
            with self.subTest(approval=approval):
                result = evaluate(self.request, self.policy, now=self.now, training_valid_until=self.end, approval=approval)
                self.assertEqual(result, Decision.APPROVAL_REQUIRED)

    def test_policy_update_invalidates_approval(self):
        result = evaluate(self.request, self.policy, now=self.now, training_valid_until=self.end, approval=Approval(self.request.request_id, "camera-v1"))
        self.assertEqual(result, Decision.APPROVAL_STALE)

    def test_current_approval_allows_booking(self):
        result = evaluate(self.request, self.policy, now=self.now, training_valid_until=self.end, approval=Approval(self.request.request_id, self.policy.version))
        self.assertEqual(result, Decision.READY_TO_BOOK)

    def test_zero_duration_or_past_slot_is_invalid(self):
        for start, end in ((self.start, self.start), (self.now - timedelta(hours=1), self.end)):
            with self.subTest(start=start, end=end):
                request = Request(self.request.request_id, start, end)
                self.assertEqual(evaluate(request, self.policy, now=self.now), Decision.INVALID_SLOT)

    def test_rejects_naive_timestamps(self):
        with self.assertRaisesRegex(ValueError, "time zone"):
            evaluate(self.request, self.policy, now=self.now.replace(tzinfo=None))


if __name__ == "__main__":
    unittest.main()
