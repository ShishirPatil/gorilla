import unittest
from unittest.mock import patch

from bfcl_eval.eval_checker.multi_turn_eval import multi_turn_utils
from bfcl_eval.eval_checker.multi_turn_eval.func_source_code.posting_api import (
    TwitterAPI,
)
from bfcl_eval.eval_checker.multi_turn_eval.multi_turn_checker import multi_turn_checker


class TestPostingAPI(unittest.TestCase):
    @patch.dict(vars(multi_turn_utils))  # Restore the backend cache after scoring.
    def test_scores_do_not_depend_on_earlier_mentions(self):
        entry = {
            "id": "multi_turn_base_0",
            "initial_config": {"TwitterAPI": {"authenticated": True}},
            "involved_classes": ["TwitterAPI"],
        }
        post = "post_tweet(content='Hello')"
        status = "posting_get_login_status()"
        reference = [[post], [status]]

        def score(name, calls):
            result = multi_turn_checker(
                calls, reference, entry, "multi_turn_base", name
            )
            return result["valid"]

        correct = [[["post_tweet(content='Hello', mentions=[])"]], [[status]]]
        extra = "mention(tweet_id=0, mentioned_usernames=['@alice'])"
        # An extra mention must affect neither the reference nor the next answer.
        verdicts = [
            score("before", correct),
            score("extra", [[[post]], [[extra, status]]]),
            score("after", correct),
        ]
        self.assertEqual(verdicts, [True, False, True])

    def test_tweet_owns_its_lists(self):
        api = TwitterAPI()
        api._load_scenario({"authenticated": True})
        tags = ["#news"]
        mentions = ["@alice"]
        tweet = api.post_tweet("Hello", tags=tags, mentions=mentions)
        api.mention(tweet["id"], ["@bob"])
        tags.append("#later")
        self.assertEqual(mentions, ["@alice"])
        self.assertEqual(tweet["mentions"], ["@alice", "@bob"])
        self.assertEqual(tweet["tags"], ["#news"])
