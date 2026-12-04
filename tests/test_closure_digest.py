import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from backend.closure_digest import LocalClosureQueue, deliver_closure_emails


class ClosureDigestTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.queue = LocalClosureQueue(temp.name)
        self.vendors = ["one@example.org", "two@example.org"]

    def enqueue(self, minute, job_id):
        self.queue.enqueue([{"job_id": job_id, "title": f"RN <{job_id}>"}],
                           self.vendors, minute, "2026-12-04")

    def flush(self, now, send):
        with patch("backend.closure_digest.time", return_value=now):
            deliver_closure_emails(self.queue, send)

    def test_separate_requests_share_a_minute_and_each_vendor_gets_one_email(self):
        for job_id in ("A", "B", "B", "C"):
            self.enqueue(600, job_id)
        self.enqueue(660, "D")
        messages = []

        def send(*message):
            messages.append(message)
            return True

        self.flush(659, send)
        self.assertEqual(messages, [])
        self.flush(665, send)
        self.assertCountEqual([row[0] for row in messages], self.vendors)
        for _, subject, body, plain in messages:
            self.assertEqual(subject, "3 Jobs Closed")
            for job_id in "ABC":
                self.assertEqual(plain.count(f"({job_id})"), 1)
                self.assertIn(f"RN &lt;{job_id}&gt;", body)
            self.assertNotIn("(D)", plain)

        self.flush(725, send)
        self.assertEqual([row[1] for row in messages[2:]], ["Job Closed: RN <D>"] * 2)

    def test_two_workers_and_restart_retry_only_unsent_batch(self):
        self.enqueue(600, "A")
        queues = [self.queue, LocalClosureQueue(self.queue.path.parent)]
        with ThreadPoolExecutor(2) as pool:
            batches = list(pool.map(lambda queue: queue.claim(665), queues))
        first, second = batches
        self.assertNotEqual(first[0], second[0])
        self.assertIsNone(self.queue.claim(665))
        self.queue.finish(first[2], True, 665)
        self.queue.finish(second[2], False, 665)
        self.assertIsNone(self.queue.claim(666))

        restarted = LocalClosureQueue(self.queue.path.parent)
        retry = restarted.claim(965)
        self.assertEqual(retry[0], second[0])
        # Recover if a worker stops before it records the send outcome.
        recovered = restarted.claim(2000)
        self.assertEqual(recovered[:2], retry[:2])
        restarted.finish(retry[2], True, 2000)
        restarted.finish(recovered[2], True, 2000)
        self.assertIsNone(restarted.claim(3000))
