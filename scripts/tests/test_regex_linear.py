"""Düzenli ifadeler geri izlemesiz, doğrusal sürede biter (Sonar S8786).

Her vaka, eski desenin karesel ya da kübik süreye girdiği girdiyle çağrılır (ölçülen eski
süreler: 5 bin karakterde backlog bağımlılık deseni 51 sn, sesli okuma tablo ayracı 100 sn,
sihirbaz kod çiti 51 sn; diğerleri 30 bin karakterde 0,3–4 sn). Sınır cömert (300 ms): amaç
mikro ölçüm değil, karesel davranışın geri gelmesini yakalamak.
"""
from __future__ import annotations

import time

import pytest

N = 30000
LIMIT_S = 0.3


def _elapsed(fn) -> float:
    started = time.perf_counter()
    fn()
    return time.perf_counter() - started


def _cases():
    from backend.features.backlog_executor import _dependencies, _formats, _queue
    from backend.features.backlog_executor.engines import transport
    from backend.features.git_ops import GitOps
    from backend.features.scan_pipeline import reviewer
    from backend.features.voice import speech_text_normalizer as speech
    from backend.features import wizard_llm_scaffold
    from backend.guards import output_filter
    from backend import logging_config
    from backend.routers.remote_cc import _chat_job

    rules = dict(output_filter._RULES)
    return {
        "bağımlılık ⛔ … BİTMEDEN": lambda: [p.search("⛔" + " " * N) for p in _dependencies._DEPENDENCY_PATTERNS[:1]],
        "retry sayacı": lambda: _formats._strip_retry_marker(" " * N + "x"),
        "birleştirme işareti": lambda: _formats._strip_merge_marker(" " * N + "x"),
        "önceki deneme notu": lambda: _formats.previous_attempt_branch(" " * N + "x"),
        "kullanıcı eylemi başlığı": lambda: _queue._USER_ACTION_HEADING_RE.match("##" + " " * N),
        "STATUS: blocked nedeni": lambda: transport.AnswerValidator.blocked_reason("STATUS: BLOCKED" + " -" * N),
        "git kimlik maskesi": lambda: GitOps._sanitize("http://a" + ":a" * N, ""),
        "inceleyici kod çiti": lambda: list(reviewer._FENCE_RE.finditer("```" + " " * N)),
        "yüzde": lambda: speech._PERCENT_RE.sub("x", "1" * N),
        "sesli kod çiti": lambda: speech._CODE_FENCE_RE.sub("x", "```" + "a" * N),
        "tablo ayracı": lambda: speech._TABLE_SEP_RE.match(" " * N + "x"),
        "tire": lambda: speech._replace_dashes(" " * N + "x"),
        "satır sonu boşluğu": lambda: speech._collapse_whitespace(" \t\f" * (N // 3) + "x"),
        "sihirbaz kod çiti": lambda: wizard_llm_scaffold._CODE_FENCE_RE.search("```" + " " * N),
        "filtre chmod": lambda: rules["chmod -R wide"].search("chmod -R " + "7" * N),
        "filtre git push": lambda: rules["git push --force"].search("git push " * (N // 9)),
        "filtre wget": lambda: rules["wget|bash RCE"].search("wget " + "-O -" * (N // 4)),
        "filtre docker": lambda: rules["docker rm all"].search("docker rm " * (N // 10)),
        "günlük bot jetonu": lambda: logging_config._BOT_TOKEN_PATTERN.sub("x", "1" * N),
        "NEEDS_OWNER": lambda: _chat_job._NEEDS_OWNER_RE.match("NEEDS_OWNER:" + " " * N),
    }


@pytest.mark.parametrize("name", list(_cases()))
def test_regex_finishes_in_linear_time(name):
    assert _elapsed(_cases()[name]) < LIMIT_S


# ── Anlam korundu: eski desenle aynı sonuç ───────────────────────────────

@pytest.mark.parametrize("text,expected", [
    ("a — b", "a, b"), ("a—b", "a, b"), ("a  –  b — c", "a, b, c"), ("a — — b", "a, , b"),
    ("— a", ", a"), ("a —", "a, "), ("yok", "yok"),
])
def test_replace_dashes_matches_old_pattern(text, expected):
    import re

    from backend.features.voice.speech_text_normalizer import _replace_dashes

    assert _replace_dashes(text) == re.sub(r"\s*[—–]\s*", ", ", text) == expected


@pytest.mark.parametrize("line", [
    "- [ ] X (1/3 başarısız)\n", "- [ ] X   (2/3 başarısız) (3/3 başarısız)\n", "- [ ] X\n",
    "- [~] X ⏸ birleştirme bekliyor: exec/a/b\n", "- [~] X  ⚠️ birleştirilemedi: exec/c\n",
    "- [ ] X (önceki deneme exec/r/x dalında, commit abc123)\n",
])
def test_marker_removal_matches_old_leading_space_pattern(line):
    import re

    from backend.features.backlog_executor import _formats

    old_retry = re.sub(r"\s*\((\d+)/\d+\s*başarısız\)", "", line)
    old_merge = re.sub(r"\s*(?:⏸|⚠️?)\s*(?:birleştirme bekliyor|birleştirilemedi):\s*\S+", "", line)
    old_prev = re.sub(r"\s*\(önceki deneme (exec/\S+) dalında, commit [0-9a-f]+\)", "", line)
    assert _formats._strip_retry_marker(line) == old_retry
    assert _formats._strip_merge_marker(line) == old_merge
    assert _formats._remove_with_leading_space(_formats._PREVIOUS_ATTEMPT_RE, line) == old_prev


@pytest.mark.parametrize("text", [
    "a \n b", "a\n\nb", "a  \t\n \n  b", "tek satır  boşluk", "\n başta", "sonda \n",
])
def test_collapse_whitespace_matches_old_pattern(text):
    import re

    from backend.features.voice.speech_text_normalizer import _collapse_whitespace

    def old(t: str) -> str:
        t = re.sub(r"[ \t]+", " ", t)
        t = re.sub(r"\n{2,}", "\n", t)
        t = re.sub(r"\s*\n\s*", ". ", t)
        t = re.sub(r"\.{2,}", ".", t)
        t = re.sub(r"\s+", " ", t)
        return t.strip()

    assert _collapse_whitespace(text) == old(text)


@pytest.mark.parametrize("text", [
    "https://user:pass@host/x", "http://a:b:c@h", "git@github.com:x/y.git", "https://host/path",
    "pre http://u:p@h mid https://v:q@k post",
])
def test_git_credential_mask_matches_old_pattern(text):
    import re

    from backend.features.git_ops import GitOps

    assert GitOps._sanitize(text, "") == re.sub(r"(https?://)[^@/\s]+:[^@/\s]+@", r"\1***@", text)


@pytest.mark.parametrize("text", ["%5", "% 12,5", "12%", "1.5 %", "a1 %", "%12%", "yüzde yok", "100%%"])
def test_percent_matches_old_pattern(text):
    import re

    from backend.features.voice import speech_text_normalizer as speech

    old = re.compile(r"%\s*(\d+(?:[.,]\d+)?)|(\d+(?:[.,]\d+)?)\s*%")
    fmt = lambda m: f"yüzde {m.group(1) or m.group(2)}"  # noqa: E731
    assert speech._PERCENT_RE.sub(fmt, text) == old.sub(fmt, text)


@pytest.mark.parametrize("line", ["|---|---|", "| :-- | --: |", "|  |", "| a | b |", "|-x-|"])
def test_table_separator_matches_old_pattern(line):
    import re

    from backend.features.voice import speech_text_normalizer as speech

    old = re.compile(r"^\s*\|?[\s:|-]+\|?\s*$")
    assert bool(speech._TABLE_SEP_RE.match(line)) == bool(old.match(line))


@pytest.mark.parametrize("text", [
    "```python\nprint(1)\n```", "```\nkod\n```", "a ```x``` b", "```js\na\n``` ve ```\nb\n```", "```aç",
])
def test_code_fence_matches_old_pattern(text):
    import re

    from backend.features.voice import speech_text_normalizer as speech

    old = re.compile(r"```[^\n]*\n?(.*?)```", re.DOTALL)
    fmt = lambda m: m.group(1).strip()  # noqa: E731
    assert speech._CODE_FENCE_RE.sub(fmt, text) == old.sub(fmt, text)


_OLD_FILTER_RULES = {
    "chmod -R wide": (r"chmod\s+-R\s+[0-7]*7[0-7]*\s+/", "I"),
    "git push --force": (r"git\s+push\s+.*--force", "I"),
    "wget|bash RCE": (r"wget\s+.*-O\s*-.*\|\s*(bash|sh)\b", "IS"),
    "base64|sh": (r"base64\s+-d.*\|\s*(bash|sh)\b", "IS"),
    "docker rm all": (r"docker\s+rm\s+.*\$\(docker\s+ps", "IS"),
}


@pytest.mark.parametrize("line", [
    "chmod -R 777 /", "chmod -R 755 /srv", "chmod -R 0644 /x", "chmod -R 7 /",
    "git push origin main --force", "git push --force-with-lease", "git push", "git  push\t-f --force",
    "wget http://x -O - | bash", "wget http://x -O out", "wget -O - x | sh", "wget x | bash -O -",
    "echo eA== | base64 -d | sh", "base64 -d f | bash", "base64 -d f",
    "docker rm -f $(docker ps -aq)", "docker rm abc", "docker rm $(docker  ps -q)",
])
def test_output_filter_rules_keep_old_verdicts(line):
    import re

    from backend.guards.output_filter import _RULES

    rules = dict(_RULES)
    for name, (pattern, flags) in _OLD_FILTER_RULES.items():
        f = (re.IGNORECASE if "I" in flags else 0) | (re.DOTALL if "S" in flags else 0)
        assert bool(rules[name].search(line)) == bool(re.compile(pattern, f).search(line)), name
