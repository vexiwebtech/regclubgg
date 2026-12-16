"""Proxy parsing for the pre-flight egress check.

`proxy_requests_dict` turns a dashboard proxy string into a `requests`-style
proxies mapping. The colon-delimited `host:port:user:pass` provider format must
parse correctly (a past bug passed the raw string to `requests`, which flagged
good proxies as dead), and https-scheme proxies are mapped to http CONNECT.
"""
import unittest

import clubgg_bot as bot


class ProxyRequestsDictTests(unittest.TestCase):
    def test_colon_delimited_host_port_user_pass(self):
        d = bot.proxy_requests_dict("1.2.3.4:8000:user:pass")
        self.assertEqual(
            d,
            {
                "http": "http://user:pass@1.2.3.4:8000",
                "https": "http://user:pass@1.2.3.4:8000",
            },
        )

    def test_url_form_with_auth(self):
        d = bot.proxy_requests_dict("http://u:p@host.example:3128")
        self.assertEqual(d["http"], "http://u:p@host.example:3128")
        self.assertEqual(d["http"], d["https"])

    def test_http_and_https_entries_are_identical(self):
        d = bot.proxy_requests_dict("5.6.7.8:9000:bob:secret")
        self.assertEqual(d["http"], d["https"])
        self.assertIn("5.6.7.8:9000", d["http"])

    def test_unparseable_returns_none(self):
        self.assertIsNone(bot.proxy_requests_dict("garbage"))
        self.assertIsNone(bot.proxy_requests_dict(None))


if __name__ == "__main__":
    unittest.main()
