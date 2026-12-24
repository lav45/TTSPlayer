import unittest
from datetime import datetime, timedelta, timezone

from tests.test_api import ApiTestCase


class PagingTestCase(ApiTestCase):
    def fill(self, count, session_id="s1"):
        return [self.store.add_message(session_id, "reply", f"текст {index}") for index in range(count)]

    def ids(self, body):
        return [item["id"] for item in body["data"]]


class ActiveSessionsTest(PagingTestCase):
    def test_lists_active_sessions_only_with_their_fields(self):
        self.store.open_session("s1", "/proj", "claude-code")
        self.store.open_session("s2", "/gone", "opencode")
        self.store.close_session("s2")

        status, body, headers = self.request("GET", "/sessions")

        self.assertEqual(200, status)
        self.assertEqual("application/json; charset=utf-8", headers["Content-Type"])
        opened = self.events_of("session.opened")[0]
        self.assertEqual([{"session_id": "s1", "cwd": "/proj", "harness": "claude-code", "at": opened.at}], body)

    def test_no_sessions_is_an_empty_list(self):
        self.assertEqual((200, []), self.request("GET", "/sessions")[:2])

    def events_of(self, event_type):
        return [event for event in self.store.events_after(0) if event.type == event_type]


class MessagesPageTest(PagingTestCase):
    def test_pages_walk_back_by_prev_iterator_and_forward_by_iterator(self):
        numbers = self.fill(25)

        _, first, _ = self.request("GET", "/sessions/s1/messages")
        _, second, _ = self.request("GET", f"/sessions/s1/messages?iterator={first['prevIterator']}")
        _, third, _ = self.request("GET", f"/sessions/s1/messages?iterator={second['prevIterator']}")
        _, forward, _ = self.request("GET", f"/sessions/s1/messages?iterator={second['iterator']}")

        self.assertEqual((numbers[15:], False), (self.ids(first), first["done"]))
        self.assertEqual((numbers[5:15], False), (self.ids(second), second["done"]))
        self.assertEqual((numbers[:5], True), (self.ids(third), third["done"]))
        self.assertEqual(numbers[15:], self.ids(forward))

    def test_response_shape_and_items_without_text(self):
        number = self.fill(1)[0]

        status, body, _ = self.request("GET", "/sessions/s1/messages")

        self.assertEqual(200, status)
        created = self.store.events_after(0)[-1]
        self.assertEqual(
            {"data": [{"id": number, "kind": "reply", "title": "текст 0", "at": created.at}],
             "iterator": str(number), "prevIterator": f"-{number}", "done": True},
            body,
        )

    def test_limit_in_query(self):
        numbers = self.fill(5)

        _, body, _ = self.request("GET", "/sessions/s1/messages?limit=2")

        self.assertEqual(numbers[3:], self.ids(body))

    def test_limit_bounds_1_and_250_are_accepted(self):
        self.fill(2)

        for limit in ("1", "250", "0001"):
            with self.subTest(limit=limit):
                self.assertEqual(200, self.request("GET", f"/sessions/s1/messages?limit={limit}")[0])

    def test_bad_limit_or_iterator_is_400_with_reason(self):
        self.fill(2)
        queries = ("limit=0", "limit=251", "limit=x", "limit=", "limit=-1", "limit=+1", "limit=1_0", "limit=%D9%A1",
                   "limit=1&limit=2", "limit=" + "9" * 5000,
                   "iterator=abc", "iterator=--3", "iterator=", "iterator=-", "iterator=+3", "iterator=1_0",
                   "iterator=%D9%A1", "iterator=3-", "iterator=1&iterator=2", "iterator=" + "9" * 5000,
                   "iterator=9223372036854775808")
        for query in queries:
            with self.subTest(query=query[:40]):
                status, body, _ = self.request("GET", f"/sessions/s1/messages?{query}")

                self.assertEqual(400, status)
                self.assertTrue(body["error"].startswith(query.split("=")[0]), body)

    def test_largest_integer_iterator_is_a_page(self):
        numbers = self.fill(2)

        _, newer, _ = self.request("GET", "/sessions/s1/messages?iterator=9223372036854775807")
        _, older, _ = self.request("GET", "/sessions/s1/messages?iterator=-9223372036854775807")

        self.assertEqual(([], numbers), (self.ids(newer), self.ids(older)))

    def test_unknown_session_is_404_and_closed_session_is_paged(self):
        numbers = self.fill(2)
        self.store.close_session("s1")

        self.assertEqual(404, self.request("GET", "/sessions/nope/messages")[0])
        self.assertEqual(numbers, self.ids(self.request("GET", "/sessions/s1/messages")[1]))

    def test_bad_query_of_unknown_session_is_400(self):
        self.assertEqual(400, self.request("GET", "/sessions/nope/messages?limit=0")[0])

    def test_session_id_is_percent_decoded(self):
        number = self.store.add_message("a b", "reply", "раз")

        self.assertEqual([number], self.ids(self.request("GET", "/sessions/a%20b/messages")[1]))


class DefaultLimitTest(PagingTestCase):
    PAGE_LIMIT = 3

    def test_server_page_limit_is_the_default_size(self):
        numbers = self.fill(5)

        _, body, _ = self.request("GET", "/sessions/s1/messages")

        self.assertEqual(numbers[2:], self.ids(body))


class MessageTextTest(PagingTestCase):
    def test_gives_message_with_text(self):
        number = self.store.add_message("s1", "question", "вопрос?")

        status, body, _ = self.request("GET", f"/sessions/s1/messages/{number}")

        self.assertEqual(200, status)
        created = self.store.events_after(0)[-1]
        self.assertEqual(
            {"id": number, "session_id": "s1", "kind": "question", "text": "вопрос?", "at": created.at}, body
        )

    def test_number_of_another_session_or_unknown_is_404(self):
        number = self.store.add_message("s1", "reply", "раз")
        self.store.open_session("s2", "/q", "opencode")

        for path in (f"/sessions/s2/messages/{number}", f"/sessions/s1/messages/{number + 100}",
                     f"/sessions/nope/messages/{number}"):
            with self.subTest(path=path):
                status, body, _ = self.request("GET", path)

                self.assertEqual(404, status)
                self.assertIn("error", body)

    def test_number_removed_by_retention_is_404(self):
        number = self.store.add_message("s1", "reply", "старое")
        with self.store.transaction() as db:
            db.execute("UPDATE messages SET at = '2000-01-01T00:00:00+00:00' WHERE id = ?", (number,))
        self.store.purge(datetime.now(timezone.utc), timedelta(days=30))

        self.assertEqual(404, self.request("GET", f"/sessions/s1/messages/{number}")[0])

    def test_not_a_number_or_out_of_range_is_404(self):
        self.fill(1)

        for tail in ("abc", "-1", "1.5", "", "9" * 5000, "9223372036854775808", "%D9%A1"):
            with self.subTest(tail=tail[:30]):
                self.assertEqual(404, self.request("GET", f"/sessions/s1/messages/{tail}")[0])

    def test_post_to_message_path_is_405_with_allow_get(self):
        status, _, headers = self.request("POST", "/sessions/s1/messages/1", {})

        self.assertEqual((405, "GET"), (status, headers["Allow"]))


if __name__ == "__main__":
    unittest.main()
