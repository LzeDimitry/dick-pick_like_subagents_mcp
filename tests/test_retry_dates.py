import calendar
import unittest

from throttle import retry_delay

NOW = calendar.timegm((2015, 10, 21, 7, 27, 0, 0, 0, 0))
DATE_429 = {
    "data": {
        "statusCode": 429,
        "responseHeaders": {"retry-after": "Wed, 21 Oct 2015 07:28:00 GMT"},
    }
}


class RetryDelayTest(unittest.TestCase):
    def test_nested_retry_after_seconds(self):
        error = {"data": {"statusCode": 429, "responseHeaders": {"retry-after": "45"}}}
        self.assertEqual(retry_delay(error), 45)

    def test_http_date_relative_to_fixed_now(self):
        self.assertEqual(retry_delay(DATE_429, now=NOW), 60)

    def test_text_429_without_header(self):
        self.assertEqual(retry_delay("HTTP 429 Too Many Requests"), 0)

    def test_invalid_429_header(self):
        error = {
            "data": {"statusCode": 429, "responseHeaders": {"retry-after": "invalid"}}
        }
        self.assertEqual(retry_delay(error), 0)

    def test_unrelated_429_and_500(self):
        self.assertIsNone(retry_delay("at line 429"))
        self.assertIsNone(retry_delay("HTTP 500 Internal Server Error"))
        self.assertIsNone(
            retry_delay(
                {"data": {"statusCode": 500, "responseHeaders": {"retry-after": "45"}}}
            )
        )

    def test_nested_429_without_header(self):
        self.assertEqual(retry_delay({"data": {"statusCode": 429}}), 0)


if __name__ == "__main__":
    unittest.main()
