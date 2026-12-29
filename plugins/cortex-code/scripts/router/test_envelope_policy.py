#!/usr/bin/env python3
"""Unit tests for envelope_policy.decide().

Run: python3 test_envelope_policy.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from envelope_policy import decide


def expect(envelope, tool, action, resource, want_behavior):
    behavior, reason = decide(envelope, tool, action, resource)
    ok = behavior == want_behavior
    tag = "PASS" if ok else "FAIL"
    print(f"[{tag}] {envelope:<8} {tool:<12} {resource!r:<60}  "
          f"got={behavior} want={want_behavior}")
    if not ok:
        print(f"       reason: {reason}")
    return ok


cases = [
    # RO: read-only SQL
    ("RO", "SQL", "execute_command", "SELECT 1",                       "allow"),
    ("RO", "SQL", "execute_command", "SHOW WAREHOUSES",                "allow"),
    ("RO", "SQL", "execute_command", "  select count(*) from t",       "allow"),
    ("RO", "SQL", "execute_command", "CREATE TABLE foo (x INT)",       "deny"),
    ("RO", "SQL", "execute_command", "DROP TABLE foo",                 "deny"),
    ("RO", "SQL", "execute_command", "INSERT INTO t VALUES (1)",       "deny"),
    # RO: file ops
    ("RO", "Read",  "file_read",  "/tmp/x",                            "allow"),
    ("RO", "Write", "file_write", "/tmp/x",                            "deny"),
    ("RO", "Edit",  "file_edit",  "/tmp/x",                            "deny"),
    # RO: bash -- redirect makes it a write
    ("RO", "Bash", "execute_command", "ls /tmp",                       "allow"),
    ("RO", "Bash", "execute_command", "cat /etc/hosts",                "allow"),
    ("RO", "Bash", "execute_command", "echo hi > /tmp/foo",            "deny"),
    ("RO", "Bash", "execute_command", "echo hi >> /tmp/foo",           "deny"),
    ("RO", "Bash", "execute_command", "ls && rm -rf /tmp/x",           "deny"),
    ("RO", "Bash", "execute_command", "cat $(echo /etc/passwd)",       "deny"),
    ("RO", "Bash", "execute_command", "sudo ls",                       "deny"),
    # RW: allow most, block destructive
    ("RW", "SQL",  "execute_command", "DROP TABLE prod",               "allow"),
    ("RW", "Write","file_write",      "/tmp/x",                        "allow"),
    ("RW", "Bash", "execute_command", "echo hi > /tmp/foo",            "allow"),
    ("RW", "Bash", "execute_command", "rm -rf /tmp/x",                 "deny"),
    ("RW", "Bash", "execute_command", "git push --force",              "deny"),
    ("RW", "Bash", "execute_command", "git reset --hard HEAD~1",       "deny"),
    ("RW", "Bash", "execute_command", "sudo dd if=/dev/zero of=/dev/sda", "deny"),
    # RESEARCH: read + web
    ("RESEARCH", "WebSearch", "web_access", "cortex docs",             "allow"),
    ("RESEARCH", "WebFetch",  "web_access", "https://example.com",     "allow"),
    ("RESEARCH", "Read",      "file_read",  "/tmp/x",                  "allow"),
    ("RESEARCH", "SQL",       "execute_command", "SELECT 1",           "allow"),
    ("RESEARCH", "SQL",       "execute_command", "CREATE TABLE t(x)",  "deny"),
    ("RESEARCH", "Write",     "file_write", "/tmp/x",                  "deny"),
    ("RESEARCH", "Bash",      "execute_command", "echo > /tmp/x",      "deny"),
    # RO/RESEARCH: Snowflake => named-argument syntax (issue #38)
    ("RO", "Bash", "execute_command",
     "snow sql -q \"select * from table(svc!SEARCH(query => 'test', columns => ['title'], limit => 5))\"",
     "allow"),
    ("RO", "Bash", "execute_command",
     "grep -rn 'query =>' models/",
     "allow"),
    ("RESEARCH", "Bash", "execute_command",
     "snow sql -q \"SELECT * FROM t WHERE param => 'value'\"",
     "allow"),
    # Real redirects still denied under RO
    ("RO", "Bash", "execute_command", "cat a.txt >b.txt",             "deny"),
    ("RO", "Bash", "execute_command", "cat a.txt >>b.txt",            "deny"),
    ("RO", "Bash", "execute_command", "cat a.txt =>b.txt",            "deny"),
    # snow sql read-only allowed under RO/RESEARCH
    ("RO", "Bash", "execute_command", "snow sql -q \"SHOW TABLES\"",  "allow"),
    ("RESEARCH", "Bash", "execute_command", "snow sql -q \"SELECT 1\"", "allow"),
    # RO: a read-only prefix must not smuggle in a write
    ("RO", "SQL", "execute_command", "SELECT 1; DROP TABLE prod",      "deny"),
    ("RO", "SQL", "execute_command", "SELECT 1;",                      "allow"),
    ("RO", "Bash", "execute_command", "snow sql -q \"DROP TABLE prod\"", "deny"),
    ("RO", "Bash", "execute_command", "snow sql -q \"SELECT 1\" -q \"DROP TABLE t\"", "deny"),
    ("RO", "Bash", "execute_command", "snow sql -f drop.sql",          "deny"),
    ("RO", "Bash", "execute_command", "echo cm0gLXJmIH4= | base64 -d | sh", "deny"),
    ("RO", "Bash", "execute_command", "cat a.txt | grep x",            "allow"),
    ("RO", "Bash", "execute_command", "ls\ntouch /tmp/x",              "deny"),
    ("RO", "Bash", "execute_command", "find . -name '*.sql' -delete",  "deny"),
    ("RO", "Bash", "execute_command", "find . -name '*.sql'",          "allow"),
    ("RO", "Bash", "execute_command", "git diff --output=/tmp/x",      "deny"),
    ("RO", "Bash", "execute_command", "git diff --output /tmp/x",      "deny"),
    ("RO", "Bash", "execute_command", "snow sql -q \"SELECT 1\" --output-format json", "allow"),
    # RO/RESEARCH: leading SQL comments, multiline CTE/DESC/USE, and quoted snow sql newlines / ||
    ("RO", "SQL", "execute_command", "-- Check warehouse credits\nSELECT 1", "allow"),
    ("RO", "SQL", "execute_command", "/* Top rows */\nSELECT 1", "allow"),
    ("RO", "SQL", "execute_command", "-- c1\n/* c2 */\n(SELECT 1);", "allow"),
    ("RO", "SQL", "execute_command", "WITH\n  cte AS (SELECT 1)\nSELECT * FROM cte", "allow"),
    ("RO", "SQL", "execute_command", "DESC\nTABLE orders", "allow"),
    ("RO", "SQL", "execute_command", "USE\tROLE analyst", "allow"),
    ("RO", "SQL", "execute_command", "SELECT(1)", "allow"),
    ("RO", "SQL", "execute_command", "SELECT* FROM orders", "allow"),
    ("RO", "SQL", "execute_command", "SELECT/* note */ 1", "allow"),
    ("RO", "SQL", "execute_command", "SELECT'hello'", "allow"),
    ("RESEARCH", "SQL", "execute_command", "-- Check\nWITH\n  cte AS (SELECT 1)\nSELECT * FROM cte", "allow"),
    ("RO", "Bash", "execute_command", "snow sql -q \"SELECT 1\nFROM dual\"", "allow"),
    ("RO", "Bash", "execute_command", "snow sql -q \"SELECT 'a' || 'b'\"", "allow"),
    ("RO", "Bash", "execute_command", "snow sql -q \"-- note\nWITH\n  c AS (SELECT 1)\nSELECT * FROM c\"", "allow"),
    ("RO", "Bash", "execute_command", "cat reports/issue#42.txt", "allow"),
    ("RO", "Bash", "execute_command", "ls data#1", "allow"),
    # Comment/quote edge cases that must still deny under RO
    ("RO", "SQL", "execute_command", "-- comment\nDROP TABLE prod", "deny"),
    ("RO", "SQL", "execute_command", "-- comment\rDROP TABLE x /*\nSELECT 1 */", "deny"),
    ("RO", "SQL", "execute_command", "/* comment */ DROP TABLE prod", "deny"),
    ("RO", "SQL", "execute_command", "/* unclosed\nSELECT 1", "deny"),
    ("RO", "SQL", "execute_command", "-- only a comment", "deny"),
    ("RO", "SQL", "execute_command", "-- note; DROP TABLE x\nSELECT 1", "deny"),
    ("RO", "SQL", "execute_command", "WITHDRAW 100", "deny"),
    ("RO", "SQL", "execute_command", "DESCRIPTION OF t", "deny"),
    ("RO", "Bash", "execute_command", "snow sql -q \"SELECT 1\" || rm -rf /tmp/x", "deny"),
    ("RO", "Bash", "execute_command", "snow sql -q \"SELECT 1\"\ntouch /tmp/x", "deny"),
    ("RO", "Bash", "execute_command", "snow sql -q \"SELECT 1\nFROM dual; DROP TABLE x\"", "deny"),
    ("RO", "Bash", "execute_command", "snow sql -q \"unclosed", "deny"),
    ("RO", "Bash", "execute_command", "ls /dev/null # '\ntouch /tmp/pwned\n# '", "deny"),
    ("RO", "Bash", "execute_command", "ls /dev/null # \"\ntouch /tmp/pwned\n# \"", "deny"),
    ("RO", "Bash", "execute_command", "ls /nonexistent $'a\\'' || touch /tmp/pwned #'", "deny"),
    ("RO", "Bash", "execute_command", "ls /dev/null $'a\\''\ntouch /tmp/pwned\n#'", "deny"),
    ("RO", "Bash", "execute_command", 'ls /nonexistent "${x:-"a\'b"}" || echo PWNED "${x:-"a\'b"}"', "deny"),
    ("RO", "Bash", "execute_command", 'ls /dev/null "${x:-"a\'b"}"\necho PWNED "${x:-"a\'b"}"', "deny"),
    # RW: other spellings of recursive rm
    ("RW", "Bash", "execute_command", "rm -fr /tmp/x",                 "deny"),
    ("RW", "Bash", "execute_command", "rm --recursive /tmp/x",         "deny"),
    ("RW", "Bash", "execute_command", "rm -f /tmp/x.log",              "allow"),
    # DEPLOY: allow all except nuke
    ("DEPLOY", "SQL",  "execute_command", "DROP DATABASE prod",        "allow"),
    ("DEPLOY", "Bash", "execute_command", "rm -rf /",                  "deny"),
    ("DEPLOY", "Bash", "execute_command", "mkfs.ext4 /dev/sda1",       "deny"),
    ("DEPLOY", "Write","file_write",      "/etc/passwd",               "allow"),
]


def main():
    fails = 0
    for envelope, tool, action, resource, want in cases:
        if not expect(envelope, tool, action, resource, want):
            fails += 1
    print(f"\n{len(cases) - fails}/{len(cases)} passed")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
