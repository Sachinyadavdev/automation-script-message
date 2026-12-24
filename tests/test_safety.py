import unittest

from referral_sender.safety import (
    check_daily_limit,
    normalize_linkedin_url,
    random_delay_seconds,
    sanitize_message_text,
    validate_message_length,
)


class TestSafety(unittest.TestCase):
    def test_normalize_linkedin_url_variants(self):
        expected = "https://www.linkedin.com/in/jane-doe-123/"
        self.assertEqual(normalize_linkedin_url("https://linkedin.com/in/jane-doe-123?trk=abc"), expected)
        self.assertEqual(normalize_linkedin_url("http://in.linkedin.com/in/jane-doe-123/"), expected)
        self.assertEqual(normalize_linkedin_url("www.linkedin.com/in/jane-doe-123"), expected)
        self.assertEqual(normalize_linkedin_url("in/jane-doe-123"), expected)
        self.assertEqual(normalize_linkedin_url("jane-doe-123"), expected)

    def test_normalize_linkedin_url_rejects_invalid(self):
        for bad in ("", "https://example.com/in/foo", "https://www.linkedin.com/company/acme/", "javascript:alert(1)"):
            with self.assertRaises(ValueError):
                normalize_linkedin_url(bad)

    def test_check_daily_limit(self):
        self.assertEqual(check_daily_limit(5, 15), (True, 10))
        self.assertEqual(check_daily_limit(15, 15), (False, 0))
        self.assertEqual(check_daily_limit(50, 0), (True, -1))

    def test_random_delay_bounds(self):
        for _ in range(20):
            delay = random_delay_seconds(10, 20)
            self.assertGreaterEqual(delay, 10.0)
            self.assertLessEqual(delay, 20.0)
        self.assertEqual(random_delay_seconds(0, 0), 0.0)

    def test_sanitize_and_validate_length(self):
        cleaned = sanitize_message_text("Hi!\r\n\r\n\r\n\r\nHow are you?   ")
        self.assertEqual(cleaned, "Hi!\n\nHow are you?")
        self.assertEqual(validate_message_length("Hello"), (True, None))
        self.assertFalse(validate_message_length("   ")[0])
        self.assertFalse(validate_message_length("a" * 8001)[0])

    def test_playwright_browser_channel_fallback(self):
        from pathlib import Path
        from types import SimpleNamespace
        from referral_sender.senders.playwright_sender import _launch_browser_context

        calls = []

        def fake_launch(**kwargs):
            calls.append(kwargs.get("channel"))
            if kwargs.get("channel") is None:
                raise RuntimeError("Executable doesn't exist at C:\\ms-playwright\\chrome.exe")
            return "fake-context"

        pw = SimpleNamespace(chromium=SimpleNamespace(launch_persistent_context=fake_launch))
        result = _launch_browser_context(pw, Path("data/browser_profile"), headless=False)
        self.assertEqual(result, "fake-context")
        self.assertEqual(calls, [None, "chrome"])

    def test_recipient_and_aria_label_verification(self):
        from referral_sender.senders.playwright_sender import (
            _aria_label_matches_contact,
            _recipient_matches_contact,
        )

        rohit = {
            "first_name": "Rohit",
            "last_name": "Yadav",
            "full_name": "Rohit Yadav",
            "profile_url": "https://www.linkedin.com/in/rohit-yadav-a736b912a/",
        }
        er_rahul = {
            "first_name": "Er.Rahul",
            "last_name": "Kumar",
            "full_name": "Er.Rahul Kumar",
            "profile_url": "https://www.linkedin.com/in/er-rahul-kumar-8828a7180/",
        }

        # Exact name / slug matches
        self.assertTrue(_recipient_matches_contact("Rohit Yadav", [], rohit))
        self.assertTrue(_recipient_matches_contact("New message", ["https://www.linkedin.com/in/rohit-yadav-a736b912a/"], rohit))
        self.assertTrue(_recipient_matches_contact("Er.Rahul Kumar | AI Engineer", [], er_rahul))

        # Wrong recipients and generic "New message" MUST be rejected
        self.assertFalse(_recipient_matches_contact("Shubham Navgire", [], rohit))
        self.assertFalse(_recipient_matches_contact("Vivek Sengar", [], rohit))
        self.assertFalse(_recipient_matches_contact("New message", [], rohit))
        self.assertFalse(_recipient_matches_contact("Ganesh Lokavarapu", [], er_rahul))

        # Sidebar aria-labels MUST be rejected
        self.assertTrue(_aria_label_matches_contact("Message Rohit Yadav", rohit))
        self.assertTrue(_aria_label_matches_contact("", rohit))
        self.assertFalse(_aria_label_matches_contact("Message Ganesh Lokavarapu", er_rahul))
        self.assertFalse(_aria_label_matches_contact("Message Monika Saini", rohit))


if __name__ == "__main__":
    unittest.main()
