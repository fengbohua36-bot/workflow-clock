import base64
import contextlib
import datetime as dt
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

import clock


class ClockTests(unittest.TestCase):
    def test_host_key_matches_published_github_fingerprint(self):
        blob = base64.b64decode(clock.HOST_KEY.split()[2])
        digest = base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")
        self.assertEqual(digest,"+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU")

    def test_datetime_alignment_and_deadlines(self):
        day = dt.date(2026,12,10)
        clocks = iter(dt.datetime.fromisoformat(value) for value in ("2026-12-10T12:34:00+00:00","2026-12-10T12:35:00+00:00"))
        sleeps=[]
        due = clock.align(day,get_now=lambda:next(clocks),sleep=sleeps.append)
        self.assertEqual(due.isoformat(),"2026-12-10T20:35:00+08:00")
        self.assertEqual(sleeps,[60])
        for value in ("2026-12-10T10:00:00+00:00","2026-12-10T15:00:01+00:00","2026-12-11T12:35:00+00:00"):
            with self.subTest(value=value),self.assertRaises(ValueError):
                clock.align(day,get_now=lambda:dt.datetime.fromisoformat(value),sleep=lambda _:self.fail("unexpected wait"))

    def test_enqueued_timer_is_a_future_clock_not_target_credentials(self):
        responses=[{"workflow_runs":[]},{}]
        with patch.dict(os.environ,{"GITHUB_REPOSITORY":"owner/public-clock"},clear=True),patch.object(clock,"api",side_effect=responses) as api,contextlib.redirect_stdout(io.StringIO()):
            clock.enqueue(dt.date(2026,12,11),"daily")
        body=api.call_args_list[1].args[1]
        self.assertEqual(body,{"ref":"main","inputs":{"day":"2026-12-11","kind":"daily","probe_round":"first"}})

    def test_existing_pending_timer_is_not_duplicated(self):
        run={"display_title":"clock 2026-12-11 daily first","status":"waiting"}
        with patch.dict(os.environ,{"GITHUB_REPOSITORY":"owner/public-clock"},clear=True),patch.object(clock,"api",return_value={"workflow_runs":[run]}) as api,contextlib.redirect_stdout(io.StringIO()):
            clock.enqueue(dt.date(2026,12,11),"daily")
        self.assertEqual(api.call_count,1)

    def test_probe_rounds_are_bounded_and_read_only_for_target_task(self):
        env={"CLOCK_KIND":"probe","CLOCK_DAY":"2026-12-10","CLOCK_PROBE_ROUND":"first"}
        instant=dt.datetime(2026,12,10,18,0,tzinfo=clock.BEIJING)
        with patch.dict(os.environ,env,clear=True),patch.object(clock,"now",return_value=instant),patch.object(clock,"enqueue") as enqueue,patch.object(clock,"push_signal") as push,contextlib.redirect_stdout(io.StringIO()):
            clock.main()
            enqueue.assert_called_once_with(instant.date(),"probe","last")
            push.assert_called_once_with(instant.date(),"status")
        env["CLOCK_PROBE_ROUND"]="last"
        with patch.dict(os.environ,env,clear=True),patch.object(clock,"now",return_value=instant),patch.object(clock,"enqueue") as enqueue,patch.object(clock,"push_signal") as push,contextlib.redirect_stdout(io.StringIO()):
            clock.main()
            enqueue.assert_not_called()
            push.assert_not_called()

    def test_push_uses_key_stdin_and_only_changes_clock_marker(self):
        calls=[]
        env={"CLOCK_REPO_URL":"git@github.com:owner/private-target.git","CLOCK_SSH_KEY":"TEST_PRIVATE_KEY"}
        def fake_command(arguments,**kwargs):
            calls.append((arguments,kwargs))
            self.assertNotIn("TEST_PRIVATE_KEY",arguments)
            if arguments[:2]==["git","clone"]:
                Path(arguments[-1]).mkdir()
            if arguments[:2]==["git","commit"]:
                marker=Path(kwargs["cwd"])/"clock"/"dispatch.json"
                self.assertEqual(json.loads(marker.read_text())["mode"],"status")
            return ""
        @contextlib.contextmanager
        def fake_agent(key):
            self.assertEqual(key,"TEST_PRIVATE_KEY")
            yield {}
        with patch.dict(os.environ,env,clear=True),patch.object(clock,"command",side_effect=fake_command),patch.object(clock,"isolated_agent",fake_agent),contextlib.redirect_stdout(io.StringIO()):
            clock.push_signal(dt.date(2026,12,10),"status")
        add=[args for args,_ in calls if args[:2]==["git","add"]]
        self.assertEqual(add,[["git","add","--","clock/dispatch.json"]])

    def test_private_key_is_loaded_into_isolated_agent_through_stdin(self):
        calls=[]
        def fake_command(arguments,**kwargs):
            calls.append((arguments,kwargs))
            return "SSH_AUTH_SOCK=/tmp/test-agent; export SSH_AUTH_SOCK; SSH_AGENT_PID=1234; export SSH_AGENT_PID;" if arguments[0]=="ssh-agent" else ""
        with patch.object(clock,"command",side_effect=fake_command),patch.object(clock.subprocess,"run",return_value=subprocess.CompletedProcess([],0)):
            with clock.isolated_agent("TEST_KEY") as env:
                self.assertEqual(env["SSH_AGENT_PID"],"1234")
        self.assertEqual(calls[1][0],["ssh-add","-"])
        self.assertEqual(calls[1][1]["text_input"],"TEST_KEY\n")
        self.assertNotIn("TEST_KEY",calls[1][0])

    def test_windows_newlines_are_normalized_before_loading_the_key(self):
        calls=[]
        def fake_command(arguments,**kwargs):
            calls.append((arguments,kwargs))
            return "SSH_AUTH_SOCK=/tmp/test-agent; SSH_AGENT_PID=1234;" if arguments[0]=="ssh-agent" else ""
        with patch.object(clock,"command",side_effect=fake_command),patch.object(clock.subprocess,"run",return_value=subprocess.CompletedProcess([],0)):
            with clock.isolated_agent("\r\nFIRST\r\nSECOND\r\n"):
                pass
        self.assertEqual(calls[1][1]["text_input"],"FIRST\nSECOND\n")

    def test_other_host_or_arbitrary_key_commands_are_rejected(self):
        for url in ("https://example.net/repo.git","git@example.net:owner/repo.git","git@github.com:owner/repo.git;echo bad"):
            with self.subTest(url=url),patch.dict(os.environ,{"CLOCK_REPO_URL":url,"CLOCK_SSH_KEY":"TEST_KEY"},clear=True),self.assertRaises(ValueError):
                clock.push_signal(dt.date(2026,12,10),"auto")

    def test_continuation_error_does_not_suppress_todays_trigger(self):
        env={"CLOCK_KIND":"daily","CLOCK_DAY":"2026-12-10"}
        with patch.dict(os.environ,env,clear=True),patch.object(clock,"align"),patch.object(clock,"enqueue",side_effect=RuntimeError("temporary API error")),patch.object(clock,"push_signal") as push:
            with self.assertRaises(RuntimeError):
                clock.main()
            push.assert_called_once_with(dt.date(2026,12,10),"auto")

    def test_retry_repairs_missing_next_day_timer(self):
        env={"CLOCK_KIND":"retry","CLOCK_DAY":"2026-12-10","CLOCK_RETRY_MINUTES":"60"}
        with patch.dict(os.environ,env,clear=True),patch.object(clock,"align") as align,patch.object(clock,"enqueue") as enqueue,patch.object(clock,"push_signal") as push:
            clock.main()
            align.assert_called_once_with(dt.date(2026,12,10),60)
            enqueue.assert_called_once_with(dt.date(2026,12,11),"daily")
            push.assert_called_once_with(dt.date(2026,12,10),"auto")


if __name__=="__main__":
    unittest.main()
