"""First-party HTTP/PostgreSQL regression tests for comment follow presence without GROUP BY (#249).

Verifies against live PostgreSQL + Go Conduit server:
1. Empty threads return exact `{"comments": []}` for both guest and signed-in readers.
2. Self-author comments return `following: false` before self-follow and `following: true`
   after self-follow on both `POST /api/articles/:slug/comments` (scoped point lookup)
   and `GET /api/articles/:slug/comments` (thread list).
3. Independent readers observe exact reader-scoped `following` flags without cross-reader
   leakage or reverse-follow leakage:
   - guest sees `following: false` for all comments even when other users follow authors;
   - reader_a follows only author_one;
   - reader_b follows only author_two;
   - reader_c follows neither (while author_one follows reader_c in reverse).
4. Repeated authors across multiple comments keep every comment row (no collapsing, no
   duplication) in creation-time / ID order, including authors with null `bio`/`image`
   and populated `bio`/`image`, and comments whose authors have zero follow rows at all.
5. Post-insert point lookup (`POST /api/articles/:slug/comments` via `Comments.find_checked`)
   and thread list (`GET /api/articles/:slug/comments` via `Comments.of_article`) agree on
   exact wire fields and stay isolated across separate articles.

Run against a live Conduit server backed by PostgreSQL:
  BASE_URL=http://127.0.0.1:8041 \
  python3 -m unittest discover -s e2e/api -p 'comment_follow_test.py' -v
"""

from __future__ import annotations

import secrets
import unittest
from typing import Any

from comment_chronology_test import (
    ConduitCommentChronologyClient,
    ExpectedAuthor,
    ExpectedComment,
    _env,
    _safe_response_summary,
    assert_comment_list_matches,
    assert_single_comment_matches,
)


class CommentFollowPresenceTest(unittest.TestCase):
    client: ConduitCommentChronologyClient
    run_uid: str

    @classmethod
    def setUpClass(cls) -> None:
        cls.client = ConduitCommentChronologyClient(_env("BASE_URL"))
        cls.run_uid = secrets.token_hex(4)

    def _register(
        self,
        label: str,
        *,
        bio: str | None = None,
        image: str | None = None,
    ) -> tuple[ExpectedAuthor, str]:
        username = f"c249_{label}_{self.run_uid}"
        email = f"{username}@example.com"
        password = f"pw-249-{label}-{self.run_uid}"
        res = self.client.register(username, email, password)
        self.assertEqual(res[0], 201, f"register failed: {_safe_response_summary(res)}")
        token = res[1]["user"]["token"]
        self.assertIsInstance(token, str)
        self.assertTrue(token)
        if bio is not None or image is not None:
            patch: dict[str, Any] = {}
            if bio is not None:
                patch["bio"] = bio
            if image is not None:
                patch["image"] = image
            upd = self.client.update_user(token, patch)
            self.assertEqual(
                upd[0], 200, f"update_user failed: {_safe_response_summary(upd)}"
            )
        return ExpectedAuthor(username=username, bio=bio, image=image), token

    def _create_article(self, token: str, label: str) -> str:
        res = self.client.create_article(
            token,
            title=f"Comment Follow {label} {self.run_uid}",
            description=f"description {label} {self.run_uid}",
            body=f"body {label} {self.run_uid}",
        )
        self.assertEqual(
            res[0], 201, f"create_article failed: {_safe_response_summary(res)}"
        )
        slug = res[1]["article"]["slug"]
        self.assertIsInstance(slug, str)
        self.assertTrue(slug)
        return slug

    def _post_comment(
        self,
        token: str,
        slug: str,
        *,
        body: str,
        author: ExpectedAuthor,
        expected_following: bool,
    ) -> ExpectedComment:
        res = self.client.add_comment(token, slug, body)
        self.assertEqual(
            res[0], 201, f"add_comment failed: {_safe_response_summary(res)}"
        )
        self.assertEqual(
            sorted(res[1].keys()),
            ["comment"],
            f"unexpected POST comment keys: {_safe_response_summary(res)}",
        )
        comment = res[1]["comment"]
        expected = ExpectedComment(
            comment_id=comment["id"],
            body=body,
            created_at=comment["createdAt"],
            updated_at=comment["updatedAt"],
            author=author,
            following=expected_following,
        )
        assert_single_comment_matches(
            comment,
            expected,
            context=f"POST /api/articles/{slug}/comments",
        )
        return expected

    @staticmethod
    def _as_viewer(comment: ExpectedComment, *, following: bool) -> ExpectedComment:
        return ExpectedComment(
            comment_id=comment.comment_id,
            body=comment.body,
            created_at=comment.created_at,
            updated_at=comment.updated_at,
            author=comment.author,
            following=following,
        )

    def test_empty_thread_guest_and_signed_in(self) -> None:
        _owner, owner_tok = self._register("empty_owner")
        _reader, reader_tok = self._register("empty_reader")
        empty_slug = self._create_article(owner_tok, "empty")

        assert_comment_list_matches(
            self.client.list_comments(empty_slug),
            [],
            viewer_label="empty-guest",
        )
        assert_comment_list_matches(
            self.client.list_comments(empty_slug, token=reader_tok),
            [],
            viewer_label="empty-signed-in",
        )

    def _follow(self, token: str, target_username: str) -> None:
        res = self.client.follow(token, target_username)
        self.assertEqual(res[0], 200, f"follow failed: {_safe_response_summary(res)}")
        self.assertIs(res[1]["profile"]["following"], True)

    def _unfollow(self, token: str, target_username: str) -> None:
        res = self.client.request(
            "DELETE",
            f"/api/profiles/{target_username}/follow",
            token=token,
        )
        self.assertEqual(res[0], 200, f"unfollow failed: {_safe_response_summary(res)}")
        self.assertIs(res[1]["profile"]["following"], False)

    def test_guest_independent_readers_repeated_authors_and_missing_pairs(
        self,
    ) -> None:
        # Authors:
        # - author_one: populated bio/image, followed by reader_a
        # - author_two: null bio/image, followed by reader_b
        # - author_unfollowed: populated bio, null image, followed by NOBODY (missing follow pairs)
        author_one, author_one_tok = self._register(
            "author1",
            bio=f"Bio one {self.run_uid}",
            image=f"https://example.com/c249/{self.run_uid}/a1.png",
        )
        author_two, author_two_tok = self._register("author2")
        author_unfollowed, author_unfollowed_tok = self._register(
            "author3",
            bio=f"Unfollowed bio {self.run_uid}",
        )
        _reader_a, reader_a_tok = self._register("reader_a")
        _reader_b, reader_b_tok = self._register("reader_b")
        reader_c, reader_c_tok = self._register("reader_c")

        # Establish follow graph:
        # - reader_a -> author_one
        # - reader_b -> author_two
        # - author_one -> reader_c (reverse edge; reader_c must still see following=False)
        self._follow(reader_a_tok, author_one.username)
        self._follow(reader_b_tok, author_two.username)
        self._follow(author_one_tok, reader_c.username)

        slug = self._create_article(author_one_tok, "thread")
        other_slug = self._create_article(author_one_tok, "other")

        # Post comments with repeated authors and missing follow pairs:
        # [c1(author_one), c2(author_two), c3(author_unfollowed), c4(author_one)]
        c1 = self._post_comment(
            author_one_tok,
            slug,
            body=f"c1 author_one first {self.run_uid}",
            author=author_one,
            expected_following=False,
        )
        c2 = self._post_comment(
            author_two_tok,
            slug,
            body=f"c2 author_two null profile {self.run_uid}",
            author=author_two,
            expected_following=False,
        )
        c3 = self._post_comment(
            author_unfollowed_tok,
            slug,
            body=f"c3 author_unfollowed {self.run_uid}",
            author=author_unfollowed,
            expected_following=False,
        )
        c4 = self._post_comment(
            author_one_tok,
            slug,
            body=f"c4 author_one repeat {self.run_uid}",
            author=author_one,
            expected_following=False,
        )
        c_other = self._post_comment(
            author_one_tok,
            other_slug,
            body=f"c_other separate article {self.run_uid}",
            author=author_one,
            expected_following=False,
        )

        # Guest: all false, all 4 rows preserved in order, other article excluded.
        assert_comment_list_matches(
            self.client.list_comments(slug),
            [
                self._as_viewer(c1, following=False),
                self._as_viewer(c2, following=False),
                self._as_viewer(c3, following=False),
                self._as_viewer(c4, following=False),
            ],
            viewer_label="guest",
        )

        # reader_a: follows author_one only (both c1 and c4 true, c2 and c3 false).
        assert_comment_list_matches(
            self.client.list_comments(slug, token=reader_a_tok),
            [
                self._as_viewer(c1, following=True),
                self._as_viewer(c2, following=False),
                self._as_viewer(c3, following=False),
                self._as_viewer(c4, following=True),
            ],
            viewer_label="reader_a",
        )

        # reader_b: follows author_two only (c2 true, c1/c3/c4 false).
        assert_comment_list_matches(
            self.client.list_comments(slug, token=reader_b_tok),
            [
                self._as_viewer(c1, following=False),
                self._as_viewer(c2, following=True),
                self._as_viewer(c3, following=False),
                self._as_viewer(c4, following=False),
            ],
            viewer_label="reader_b",
        )

        # reader_c: follows nobody (reverse follow author_one -> reader_c must not leak).
        assert_comment_list_matches(
            self.client.list_comments(slug, token=reader_c_tok),
            [
                self._as_viewer(c1, following=False),
                self._as_viewer(c2, following=False),
                self._as_viewer(c3, following=False),
                self._as_viewer(c4, following=False),
            ],
            viewer_label="reader_c",
        )

        # Other article remains isolated with only its own comment.
        assert_comment_list_matches(
            self.client.list_comments(other_slug, token=reader_a_tok),
            [self._as_viewer(c_other, following=True)],
            viewer_label="other-article-reader_a",
        )
        assert_comment_list_matches(
            self.client.list_comments(other_slug),
            [self._as_viewer(c_other, following=False)],
            viewer_label="other-article-guest",
        )

    def test_self_follow_and_reader_unfollow_reflect_in_post_and_get(self) -> None:
        author, author_tok = self._register(
            "self_author",
            bio=f"Self bio {self.run_uid}",
            image=f"https://example.com/c249/{self.run_uid}/self.png",
        )
        peer, peer_tok = self._register("self_peer")
        _watcher, watcher_tok = self._register("self_watcher")
        self._follow(watcher_tok, author.username)

        slug = self._create_article(author_tok, "self_toggle")
        c1 = self._post_comment(
            author_tok,
            slug,
            body=f"before self-follow {self.run_uid}",
            author=author,
            expected_following=False,
        )
        c2 = self._post_comment(
            peer_tok,
            slug,
            body=f"peer comment {self.run_uid}",
            author=peer,
            expected_following=False,
        )

        assert_comment_list_matches(
            self.client.list_comments(slug, token=author_tok),
            [
                self._as_viewer(c1, following=False),
                self._as_viewer(c2, following=False),
            ],
            viewer_label="self-before-follow",
        )

        # Self-follow: both POST (find_checked) and GET reflect following=True for own comments.
        self._follow(author_tok, author.username)
        c3 = self._post_comment(
            author_tok,
            slug,
            body=f"after self-follow {self.run_uid}",
            author=author,
            expected_following=True,
        )
        assert_comment_list_matches(
            self.client.list_comments(slug, token=author_tok),
            [
                self._as_viewer(c1, following=True),
                self._as_viewer(c2, following=False),
                self._as_viewer(c3, following=True),
            ],
            viewer_label="self-after-follow",
        )

        # Confirm watcher sees following=True for author before unfollowing, then
        # unfollow flips watcher back to following=False without dropping any comments.
        assert_comment_list_matches(
            self.client.list_comments(slug, token=watcher_tok),
            [
                self._as_viewer(c1, following=True),
                self._as_viewer(c2, following=False),
                self._as_viewer(c3, following=True),
            ],
            viewer_label="watcher-before-unfollow",
        )
        self._unfollow(watcher_tok, author.username)
        assert_comment_list_matches(
            self.client.list_comments(slug, token=watcher_tok),
            [
                self._as_viewer(c1, following=False),
                self._as_viewer(c2, following=False),
                self._as_viewer(c3, following=False),
            ],
            viewer_label="watcher-after-unfollow",
        )


if __name__ == "__main__":
    unittest.main()
