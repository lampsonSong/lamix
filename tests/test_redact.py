"""脱敏模块单测：密钥形态必须掩码，占位符必须放行。

回归背景：2026-12-01 用户在对话里粘贴了 MiniMax key，被 agent.py 的 dispatch
日志、session trace、errors.jsonl、skill 审计四处原样落盘。本测试锁住
「写盘前脱敏」这一行为。
"""

from src.core.redact import MASK, redact_obj, redact_text


class TestKeyValue:
    """键值对形态。"""

    def test_yaml_colon(self) -> None:
        assert redact_text("api_key: sk-cp-abcdefghijklmnopqrstuvwxyz") == f"api_key: {MASK}"

    def test_json_quotes(self) -> None:
        out = redact_text('{"api_key": "ghp_abcdefghijklmnopqrstuvwxyz012345"}')
        assert "ghp_" not in out
        assert MASK in out

    def test_password_assign(self) -> None:
        assert redact_text("password=Fk9@qwErTy21") == f"password={MASK}"

    def test_token_key(self) -> None:
        assert redact_text('{"token": "abcdefghijklmnopqrstuvwxyz"}') == f'{{"token": "{MASK}"}}'


class TestBearer:
    def test_bearer_masked(self) -> None:
        out = redact_text("Authorization: Bearer sk-ant-api03-XXXXXXXXXXXX")
        assert "sk-ant" not in out
        assert "Bearer ***REDACTED***" in out


class TestBarePrefix:
    """裸前缀形态（与本次事故同形；样例值均为虚构，禁止放真实密钥）。"""

    def test_sk_cp_in_shell_command(self) -> None:
        cmd = "printf '%s' 'sk-cp-FaKeFaKe0123456789FaKeFaKe01' | lamix vault set k"
        out = redact_text(cmd)
        assert "FaKeFaKe" not in out
        assert MASK in out

    def test_short_sk_not_masked(self) -> None:
        """短于 8 字符的 sk- 不误伤（如文档示例 sk-abc）。"""
        assert redact_text("prefix sk-abc end") == "prefix sk-abc end"


class TestBigModel:
    def test_bigmodel_style(self) -> None:
        out = redact_text("api_key: 0123456789abcdef0123456789abcdef.FakeKeyForRedactTest1")
        assert "FakeKeyForRedactTest1" not in out
        assert MASK in out


class TestPlaceholdersPassThrough:
    """占位符必须放行——否则会把「引用 vault 键名」的正常写法糊掉。"""

    def test_env_var(self) -> None:
        assert redact_text("api_key: $MINIMAX_API_KEY") == "api_key: $MINIMAX_API_KEY"

    def test_env_var_braces(self) -> None:
        assert redact_text("password: ${DB_PASS}") == "password: ${DB_PASS}"

    def test_angle_placeholder(self) -> None:
        assert redact_text("api_key: <hidden>") == "api_key: <hidden>"

    def test_x_placeholder(self) -> None:
        assert redact_text("password: xxxxxxxx") == "password: xxxxxxxx"

    def test_none_literal(self) -> None:
        assert redact_text("api_key: None") == "api_key: None"


class TestNonStringAndEmpty:
    def test_empty_string(self) -> None:
        assert redact_text("") == ""

    def test_non_string_passthrough(self) -> None:
        assert redact_text(12345) == 12345  # type: ignore[arg-type]

    def test_plain_text_untouched(self) -> None:
        plain = "ls -la ~/.lamix/config.yaml | head -60"
        assert redact_text(plain) == plain


class TestRedactObj:
    def test_nested_dict(self) -> None:
        obj = {
            "cmd": "token=abcdefgh12345678",
            "nested": ["sk-abcdefghijklmn"],
            "num": 42,
            "keep": "plain text",
        }
        out = redact_obj(obj)
        assert out["cmd"] == f"token={MASK}"
        assert out["nested"] == [MASK]
        assert out["num"] == 42
        assert out["keep"] == "plain text"

    def test_tuple_preserved(self) -> None:
        assert redact_obj(("sk-abcdefghijkl", 1)) == (MASK, 1)

    def test_idempotent(self) -> None:
        once = redact_text("api_key: sk-cp-abcdefghijklmno")
        assert redact_text(once) == once
