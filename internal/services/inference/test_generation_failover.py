"""Hosted providers (Chutes, Engy) and optional failover, through the real /generate handler.

Synthetic and offline: two local plain-HTTP stubs on 127.0.0.1 stand in for the primary and
the failover provider, each with its own ledger file; fixture keys only, no network.
"""
import contextlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

for name, attrs in [("sentence_transformers", ["CrossEncoder", "SentenceTransformer"]),
                    ("transformers", ["AutoModelForCausalLM", "AutoTokenizer"])]:
    module = types.ModuleType(name)
    for attr in attrs:
        setattr(module, attr, type(attr, (), {}))
    sys.modules[name] = module
HERE = os.environ.get("CANDIDATE_DIR", os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import service as s  # noqa: E402
from concurrency import GenerationLimiter, reset_generation_limiter_for_tests  # noqa: E402
from hosted_accounting import HostedLedger  # noqa: E402
from hosted_provider import (APPROVED_ENDPOINTS, ChutesConfig, HostedProviderError,  # noqa: E402
                             advertised_model, generation_provider)

ENGY = ChutesConfig(True, "engy/fixture-engy", "synthetic-engy-secret", "none",
                    APPROVED_ENDPOINTS["engy"], "engy", "fixture-engy")
CHUTES = ChutesConfig(True, "fixture/model", "synthetic-secret")


def output(model):
    return json.dumps({"model": model, "choices": [{"finish_reason": "stop", "message": {
        "content": "final answer"}}], "usage": {"prompt_tokens": 2, "completion_tokens": 3}}).encode()


class Provider:
    """Scripted stub: each POST takes the next behaviour ('ok', 'hang', 'drop' or a status)."""

    def __init__(self, script, model):
        self.script, self.bodies, self.headers, self.release = list(script), [], [], threading.Event()
        provider, body_ok = self, output(model)

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                provider.bodies.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                provider.headers.append(self.headers.get("Authorization"))
                kind = provider.script.pop(0) if provider.script else "ok"
                self.close_connection = True
                if kind == "hang":
                    provider.release.wait(10)
                    return
                if kind == "drop":
                    return
                if kind.isdigit():
                    body = b'{"error": "synthetic"}'
                    self.connection.sendall(b"HTTP/1.1 " + kind.encode() + b" Synthetic\r\nContent-Length: "
                                            + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body)
                    return
                self.connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: " + str(len(body_ok)).encode()
                                        + b"\r\nConnection: close\r\n\r\n" + body_ok)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = "http://127.0.0.1:%d/v1" % self.server.server_port

    def close(self):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)


def open_ledger(path, carried=None):
    lid = HostedLedger.initialize(path)
    return HostedLedger.open_existing(path, lid, max_outstanding=2, recovery_policy="carried-unknown-v1",
                                      max_concurrent=5, max_carried_unknown=carried)


def carry_unknowns(ledger, n, prefix):
    """n pending attempts no running request owns: carried unknown outcomes."""
    for i in range(n):
        attempt = ledger.begin("%s%d" % (prefix, i), "%064x" % i)
        ledger.mark_sent(attempt)
        ledger.finish_local(attempt)


class _Harness(unittest.TestCase):
    WITH_FAILOVER = True

    def setUp(self, primary=(), failover=()):
        with_failover = self.WITH_FAILOVER
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.primary_path, self.failover_path = tmp.name + "/hosted.sqlite", tmp.name + "/engy-hosted.sqlite"
        self.ledger = open_ledger(self.primary_path)
        self.primary = Provider(primary, "fixture/model")
        self.addCleanup(self.primary.close)
        self.failover = Provider(failover, "fixture-engy")
        self.addCleanup(self.failover.close)
        self.target = None
        if with_failover:
            self.target = s.HostedTarget(ENGY, open_ledger(self.failover_path, carried=8))
            self.target.base_url = self.failover.url
        reset_generation_limiter_for_tests(GenerationLimiter(5, 0))
        s.set_generate_impl_for_tests(None)
        for name, value in (("HOSTED_LEDGER", self.ledger), ("CHUTES_CONFIG", CHUTES),
                            ("GEN_OPENAI_URL", self.primary.url), ("GEN_OPENAI_TIMEOUT", 60),
                            ("GEN_ATTEMPT_TIMEOUT", 0.5), ("FAILOVER", self.target)):
            p = patch.object(s, name, value)
            p.start()
            self.addCleanup(p.stop)

    def reopen(self, **kwargs):
        self.doCleanups()
        self.setUp(**kwargs)

    def handle(self, key="k1", deadline_ms=20000):
        payload = {"query": "synthetic question", "contexts": [], "deadline_ms": deadline_ms, "request_key": key}
        h = object.__new__(s.Handler)
        h.path = "/generate"
        h.read_json = lambda: payload
        out, logs = [], io.StringIO()
        h.write_json = lambda status, body: out.append((status, body))
        with patch.object(s, "client_should_abort", side_effect=lambda handler: False), \
                contextlib.redirect_stdout(logs):
            h.do_POST()
        self.assertEqual(s._HOSTED_IN_FLIGHT, set())
        if self.target is not None:
            self.assertEqual(self.target.in_flight, set())
        events = [json.loads(line) for line in logs.getvalue().splitlines() if "generation_failover" in line]
        for e in events:
            self.assertEqual(set(e), {"event", "kind", "provider", "failover_provider", "reason"})  # no keys/bodies
        return out[0], [(e["kind"], e["provider"], e["failover_provider"], e["reason"]) for e in events]

    @staticmethod
    def rows(path):
        with contextlib.closing(sqlite3.connect("file:%s?mode=ro" % path, uri=True)) as c:
            if not c.execute("SELECT 1 FROM sqlite_master WHERE name='hosted_attempt_requests'").fetchone():
                return []   # created with the first attempt
            return c.execute("SELECT a.state, r.request_key FROM hosted_attempts a JOIN hosted_attempt_requests r "
                             "USING(id) ORDER BY a.rowid").fetchall()



class Failover(_Harness):
    def assert_served_by_failover(self, status, body):
        self.assertEqual(status, 200, body)
        # The miner keeps advertising and reporting the primary's model id.
        self.assertEqual(body["model"], s.GEN_OPENAI_MODEL)
        self.assertEqual(self.rows(self.failover_path), [("complete", "k1:r1")])
        sent = self.failover.bodies[-1]
        self.assertEqual(sent["model"], "fixture-engy")   # Engy's own model id upstream
        self.assertEqual(self.failover.headers[-1], "Bearer synthetic-engy-secret")

    def test_stalled_primary_moves_to_failover(self):
        self.reopen(primary=["hang"])
        (status, body), events = self.handle()
        self.assert_served_by_failover(status, body)
        self.assertEqual(events, [("post_dispatch", "chutes", "engy", "TimeoutError")])
        self.assertEqual(self.rows(self.primary_path), [("pending", "k1")])   # stays pending, never resent
        self.assertEqual(len(self.primary.bodies), 1)

    def test_dropped_primary_moves_to_failover(self):
        self.reopen(primary=["drop"])
        (status, body), events = self.handle()
        self.assert_served_by_failover(status, body)
        self.assertEqual(events, [("post_dispatch", "chutes", "engy", "GenerationCanceled")])

    def test_primary_5xx_moves_to_failover(self):
        self.reopen(primary=["502"])
        (status, body), events = self.handle()
        self.assert_served_by_failover(status, body)
        self.assertEqual(events, [("provider_5xx", "chutes", "engy", "HostedProviderError")])
        self.assertEqual(self.rows(self.primary_path), [("complete", "k1")])   # terminal, holds nothing

    def test_primary_429_moves_to_failover(self):
        self.reopen(primary=["429"])
        (status, body), events = self.handle()
        self.assert_served_by_failover(status, body)
        self.assertEqual(events, [("provider_429", "chutes", "engy", "HostedProviderError")])

    def test_primary_connect_failure_moves_to_failover(self):
        real, port = s.http.client.HTTPConnection.connect, self.primary.server.server_port

        def refuse_primary(conn):
            if conn.port == port:
                raise ConnectionRefusedError("synthetic")
            return real(conn)
        with patch.object(s.http.client.HTTPConnection, "connect", refuse_primary):
            (status, body), events = self.handle()
        self.assert_served_by_failover(status, body)
        self.assertEqual(events, [("pre_dispatch", "chutes", "engy", "HostedConnectFailed")])
        self.assertEqual(self.rows(self.primary_path), [])   # nothing reserved or sent on the primary
        self.assertEqual(self.primary.bodies, [])

    def test_primary_carried_unknowns_never_block_failover(self):
        # Three carried unknowns block the primary (limit two); the failover ledger is separate.
        carry_unknowns(self.ledger, 3, "old")
        self.assertFalse(s.hosted_available())
        ready, reason = s.generation_readiness()
        self.assertTrue(ready)
        self.assertIn("failover serving", reason)
        (status, body), events = self.handle()
        self.assert_served_by_failover(status, body)
        self.assertEqual(events, [("pre_dispatch", "chutes", "engy", "HostedAdmissionBlocked")])
        self.assertEqual(self.primary.bodies, [])

    def test_failover_ledger_has_its_own_carried_limit(self):
        carry_unknowns(self.target.ledger, 8, "engy-old")
        self.assertTrue(self.target.available())          # Engy carries up to 8
        carry_unknowns(self.target.ledger, 1, "engy-more")
        self.assertFalse(self.target.available())
        self.assertTrue(s.hosted_available())              # the primary is unaffected

    def test_primary_success_never_touches_failover(self):
        (status, body), events = self.handle()
        self.assertEqual(status, 200, body)
        self.assertEqual(events, [])
        self.assertEqual(self.rows(self.primary_path), [("complete", "k1")])
        self.assertEqual(self.failover.bodies, [])

    def test_failover_attempt_is_the_only_retry(self):
        self.reopen(primary=["hang"], failover=["hang"])
        with patch.object(s, "GEN_OPENAI_TIMEOUT", 1.0):
            (status, body), events = self.handle()
        self.assertEqual((status, body["error"]), (504, "generation_backend_timeout"))
        self.assertEqual(len(events), 1)
        self.assertEqual(len(self.primary.bodies), 1)
        self.assertEqual(len(self.failover.bodies), 1)

    def test_duplicate_key_never_fails_over(self):
        prior = self.ledger.begin("k1", "0" * 64)
        self.ledger.complete(prior)
        self.ledger.finish_local(prior)
        (status, body), events = self.handle()
        self.assertEqual((status, body["error"]), (409, "duplicate_request_key"))
        self.assertEqual(events, [])
        self.assertEqual(self.failover.bodies, [])

    def test_rejected_answer_never_fails_over(self):
        self.reopen(primary=["400"])
        (status, body), events = self.handle()
        self.assertNotEqual(status, 200)
        self.assertEqual(events, [])
        self.assertEqual(self.failover.bodies, [])


class WithoutFailover(_Harness):
    """Failover off: the same scripts behave exactly as before (same provider, same rules)."""
    WITH_FAILOVER = False

    def test_stall_retries_on_the_same_provider(self):
        self.reopen(primary=["hang", "ok"])
        (status, body), events = self.handle()
        self.assertEqual(status, 200, body)
        self.assertEqual(events, [])
        self.assertEqual(self.rows(self.primary_path), [("pending", "k1"), ("complete", "k1:r1")])
        self.assertEqual(self.failover.bodies, [])

    def test_429_is_not_retried(self):
        self.reopen(primary=["429"])
        (status, body), events = self.handle()
        self.assertNotEqual(status, 200)
        self.assertEqual(len(self.primary.bodies), 1)

    def test_carried_unknowns_refuse_as_before(self):
        carry_unknowns(self.ledger, 3, "old")
        (status, body), events = self.handle()
        self.assertEqual((status, body["error"]), (409, "hosted_admission_blocked"))
        self.assertEqual(s.generation_readiness()[0], False)



class ProviderConfig(unittest.TestCase):
    def key_file(self, value="synthetic-key"):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        path = os.path.join(d.name, "api-key")
        with open(path, "w") as f:
            f.write(value + "\n")
        os.chmod(path, 0o600)
        return path

    def test_provider_list(self):
        p = s.generation_providers
        self.assertEqual(p({}), (["chutes"], []))
        self.assertEqual(p({"GENERATION_PROVIDERS": " , "}), (["chutes"], []))
        self.assertEqual(p({"GENERATION_PROVIDERS": " Engy "}), (["engy"], []))
        self.assertEqual(p({"GENERATION_PROVIDERS": "engy,chutes"}), (["engy", "chutes"], []))
        self.assertEqual(p({"GENERATION_PROVIDERS": "chutes, ENGY ,chutes,engy"}), (["chutes", "engy"], []))
        self.assertEqual(p({"GENERATION_PROVIDERS": "openai,engy,openai"}), (["engy"], ["openai"]))
        self.assertEqual(p({"GENERATION_PROVIDERS": "openai"}), ([], ["openai"]))
        self.assertEqual(generation_provider({}), "chutes")
        self.assertEqual(generation_provider({"GENERATION_PROVIDERS": "x" * 40 + ",engy"}), "engy")
        self.assertEqual(p({"GENERATION_PROVIDERS": "x" * 40})[1], ["x" * 32])
        self.assertIsNone(generation_provider({"GENERATION_PROVIDERS": "openai"}))

    def test_engy_config_and_advertised_id(self):
        env = {"GEN_CHUTES_ENABLED": "true", "ENGY_API_KEY_FILE": self.key_file()}
        cfg = ChutesConfig.from_env(env, "engy")
        self.assertEqual((cfg.provider, cfg.model, cfg.request_model, cfg.base_url),
                         ("engy", "engy/qwen3.8-27b", "qwen3.8-27b", "https://api.engy.ai/v1"))
        payload, headers = cfg.request([{"role": "user", "content": "q"}], 5, 0)
        self.assertEqual(payload["model"], "qwen3.8-27b")
        self.assertEqual(headers, {"Authorization": "Bearer synthetic-key"})
        self.assertEqual(advertised_model("engy", {"ENGY_MODEL": "other.v2"}), "engy/other.v2")
        self.assertEqual(advertised_model("chutes", {"CHUTES_MODEL": "org/m"}), "org/m")
        with self.assertRaises(HostedProviderError):
            ChutesConfig.from_env(dict(env, ENGY_MODEL="org/nested"), "engy")
        with self.assertRaisesRegex(HostedProviderError, "Engy credential file unavailable"):
            ChutesConfig.from_env({"GEN_CHUTES_ENABLED": "true", "ENGY_API_KEY_FILE": "/nonexistent/api-key"}, "engy")
        # The endpoint is fixed per provider: a config pointing elsewhere refuses to build a request.
        bad = ChutesConfig(True, "engy/m", "k", "none", "https://llm.chutes.ai/v1", "engy", "m")
        with self.assertRaisesRegex(HostedProviderError, "unapproved hosted endpoint"):
            bad.request([{"role": "user", "content": "q"}], 5, 0)

    def test_engy_response_model_is_checked(self):
        out = json.loads(output("fixture-engy"))
        self.assertEqual(s.completed_hosted_text(out, ENGY.request_model)[0], "final answer")
        with self.assertRaises(HostedProviderError):
            s.completed_hosted_text(json.loads(output("another-model")), ENGY.request_model)

    def test_failover_settings(self):
        f = s.failover_settings
        self.assertEqual(f({}, "chutes"), (False, None, ""))
        self.assertEqual(f({"GENERATION_PROVIDERS": "chutes"}, "chutes"), (False, None, ""))
        self.assertEqual(f({"GENERATION_PROVIDERS": "chutes,chutes"}, "chutes"), (False, None, ""))
        self.assertEqual(f({"GENERATION_PROVIDERS": "chutes,Engy"}, "chutes"), (True, "engy", ""))
        self.assertEqual(f({"GENERATION_PROVIDERS": "engy,chutes"}, "engy"), (True, "chutes", ""))
        self.assertEqual(f({"GENERATION_PROVIDERS": "openai,engy,chutes"}, "engy"), (True, "chutes", ""))

    def test_build_failover_without_key_stays_off(self):
        with tempfile.TemporaryDirectory() as d:
            env = {"GEN_CHUTES_ENABLED": "true", "GENERATION_PROVIDERS": "chutes,engy",
                   "ENGY_LEDGER_PATH": d + "/engy-hosted.sqlite"}
            target, requested, reason = s.build_failover(env, CHUTES, 4)
        self.assertIsNone(target)
        self.assertTrue(requested)
        self.assertEqual(reason, "Engy failover: hosted credential missing or invalid")


class Startup(unittest.TestCase):
    """A clean process per case: settings are read once at import."""
    CODE = ('import sys,types,json\n'
            'sys.modules.setdefault("sentence_transformers",types.SimpleNamespace(CrossEncoder=object,SentenceTransformer=object))\n'
            'sys.modules.setdefault("transformers",types.SimpleNamespace(AutoModelForCausalLM=object,AutoTokenizer=object))\n'
            'import service as s\n'
            'print(json.dumps({"provider":s.CHUTES_CONFIG.provider,"model":s.CHUTES_CONFIG.model,'
            '"attempt":s.GEN_ATTEMPT_TIMEOUT,"failover":s.failover_status(),"ready":s.generation_readiness()[0],'
            '"carried":s.FAILOVER.ledger._carried_limit() if s.FAILOVER else None,'
            '"primary_carried":s.HOSTED_LEDGER._carried_limit() if s.HOSTED_LEDGER else None}))\n')

    def start(self, _expect_exit=0, **values):
        with tempfile.TemporaryDirectory() as d:
            for name in ("chutes", "engy"):
                os.mkdir(os.path.join(d, name))
                path = os.path.join(d, name, "api-key")
                with open(path, "w") as f:
                    f.write("synthetic-%s-key\n" % name)
                os.chmod(path, 0o600)
            env = {"PATH": os.environ.get("PATH", ""), "HOME": d, "GEN_CHUTES_ENABLED": "true",
                   "GENERATION_CONNECTOR": "chutes", "CHUTES_MODEL": "fixture/model",
                   "CHUTES_API_KEY_FILE": d + "/chutes/api-key", "ENGY_API_KEY_FILE": d + "/engy/api-key",
                   "CHUTES_LEDGER_PATH": d + "/hosted.sqlite", "ENGY_LEDGER_PATH": d + "/engy-hosted.sqlite"}
            env.update({k: v.replace("{d}", d) for k, v in values.items()})
            if os.environ.get("PYTHONPATH"):
                env["PYTHONPATH"] = os.environ["PYTHONPATH"]
            r = subprocess.run([sys.executable, "-c", self.CODE], cwd=HERE, env=env, capture_output=True,
                               text=True, timeout=60)
        if _expect_exit != 0:
            self.assertNotEqual(r.returncode, 0, r.stdout)
            return None, r.stderr
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout.strip().splitlines()[-1]), r.stderr

    def test_default_is_chutes_without_failover(self):
        out, err = self.start()
        self.assertEqual((out["provider"], out["model"], out["attempt"]), ("chutes", "fixture/model", 25.0))
        self.assertEqual(out["failover"], {"enabled": False, "provider": None, "reason": "", "ignored": []})
        self.assertEqual((out["ready"], out["primary_carried"]), (True, 2))
        self.assertNotIn("generation_failover", err)

    def test_engy_primary_with_chutes_failover(self):
        out, err = self.start(GENERATION_PROVIDERS="engy,chutes")
        self.assertEqual((out["provider"], out["model"]), ("engy", "engy/qwen3.8-27b"))
        self.assertEqual(out["failover"], {"enabled": True, "provider": "chutes", "reason": "", "ignored": []})
        self.assertEqual((out["attempt"], out["primary_carried"], out["carried"]), (12.0, 8, 2))
        self.assertTrue(out["ready"])
        self.assertIn("generation_failover_ready", err)
        self.assertNotIn("synthetic-", err)   # never a key

    def test_explicit_attempt_timeout_wins(self):
        out, _ = self.start(GENERATION_PROVIDERS="chutes,engy", GEN_ATTEMPT_TIMEOUT_SECONDS="20")
        self.assertEqual(out["attempt"], 20.0)

    def test_unusable_failover_leaves_the_primary_serving(self):
        for values, reason in (({"ENGY_API_KEY_FILE": "{d}/absent"},
                                "Engy failover: Engy credential file unavailable"),
                               ({"ENGY_LEDGER_PATH": "{d}/missing/x.sqlite"},
                                "Engy failover: hosted ledger directory missing; refusing to create it")):
            with self.subTest(values=values):
                out, err = self.start(GENERATION_PROVIDERS="chutes,engy", **values)
                self.assertEqual(out["failover"], {"enabled": False, "provider": None, "reason": reason,
                                                   "ignored": []})
                self.assertEqual((out["provider"], out["attempt"], out["ready"]), ("chutes", 25.0, True))
                self.assertIn("generation_failover_off", err)

    def test_single_entry_means_no_failover(self):
        for value in ("engy", "engy,engy", "ENGY , engy"):
            with self.subTest(value=value):
                out, err = self.start(GENERATION_PROVIDERS=value)
                self.assertEqual((out["provider"], out["attempt"], out["ready"]), ("engy", 25.0, True))
                self.assertEqual(out["failover"], {"enabled": False, "provider": None, "reason": "", "ignored": []})
                self.assertNotIn("generation_failover", err)

    def test_unknown_entries_are_ignored_and_listed(self):
        out, err = self.start(GENERATION_PROVIDERS="openai,engy,mystery,chutes")
        self.assertEqual((out["provider"], out["attempt"], out["ready"]), ("engy", 12.0, True))
        self.assertEqual(out["failover"], {"enabled": True, "provider": "chutes", "reason": "",
                                           "ignored": ["openai", "mystery"]})
        self.assertEqual(err.count("generation_provider_ignored"), 2)

    def test_list_without_a_supported_provider_refuses_generation_only(self):
        out, err = self.start(GENERATION_PROVIDERS="openai")
        self.assertFalse(out["ready"])
        self.assertIn("GENERATION_PROVIDERS names no supported provider", err)

    def test_unusable_first_entry_is_not_replaced_by_the_second(self):
        # The order is the operator's choice: a primary whose key cannot be read stops the
        # sidecar at startup, as without a list; the second provider is never promoted.
        out, err = self.start(_expect_exit=1, GENERATION_PROVIDERS="engy,chutes", ENGY_API_KEY_FILE="{d}/absent")
        self.assertIsNone(out)
        self.assertIn("Engy credential file unavailable", err)
        self.assertNotIn("generation_failover_ready", err)


if __name__ == "__main__":
    unittest.main()
