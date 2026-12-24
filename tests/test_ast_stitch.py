from ast_compressor import is_import_allowed, stitch_multi_files


def test_is_import_allowed_layer_rules():
    assert is_import_allowed("src/a.py", "src/a.py") is True  # self
    assert is_import_allowed("src/a.py", "tests/test_a.py") is False
    assert is_import_allowed("tests/test_a.py", "tests/test_b.py") is False
    assert is_import_allowed("src/contracts.py", "src/a.py") is False
    assert is_import_allowed("src/a.py", "src/b.py") is True


def test_stitch_replaces_old_and_keeps_new_function():
    original = {
        "src/a.py": '"""module doc"""\n\n\ndef old():\n    return 1\n'
    }
    fixed = {
        "src/a.py": (
            '"""module doc"""\n\n\n'
            "def old():\n    return 2\n\n\n"
            "def new_fn():\n    return 3\n"
        )
    }
    res = stitch_multi_files(original, fixed)
    out = res["src/a.py"]

    assert "return 2" in out
    assert "def new_fn" in out
    assert out.lstrip().startswith('"""module doc"""')


def test_stitch_preserves_docstring_before_imports():
    original = {
        "tests/test_x.py": (
            '"""doc"""\n'
            "from src.a import f\n\n\n"
            "def test_old():\n    assert f()\n"
        )
    }
    fixed = {
        "tests/test_x.py": (
            '"""doc"""\n'
            "from src.a import f\n\n\n"
            "def test_old():\n    assert f()\n\n\n"
            "def test_new():\n    assert True\n"
        )
    }
    res = stitch_multi_files(original, fixed)
    out = res["tests/test_x.py"]

    lines = [ln for ln in out.splitlines() if ln.strip()]
    assert lines[0] == '"""doc"""'
    assert out.index("from src.a import f") < out.index("def test_old")
    assert "def test_new" in out


def test_stitch_fixture_not_treated_as_missing_module():
    """测试文件里的 @pytest.fixture def parser() 不应被智能导包覆盖。"""
    from ast_compressor import stitch_multi_files

    original = {
        "src/log_parser.py": (
            "class RegexLogParser:\n"
            "    def parse(self, raw):\n"
            "        return None\n\n"
            "parser = RegexLogParser()\n"
        ),
        "tests/test_log_parser.py": (
            "import pytest\n"
            "from src.log_parser import RegexLogParser\n\n\n"
            "@pytest.fixture\n"
            "def parser():\n"
            "    return RegexLogParser()\n\n\n"
            "def test_x(parser):\n"
            "    parser.parse('x')\n"
        ),
    }
    fixed = {
        "tests/test_log_parser.py": (
            "import pytest\n"
            "from src.log_parser import RegexLogParser\n\n\n"
            "@pytest.fixture\n"
            "def parser():\n"
            "    return RegexLogParser()\n\n\n"
            "def test_x(parser):\n"
            "    assert parser.parse('x') is None\n"
        )
    }
    res = stitch_multi_files(original, fixed)
    out = res["tests/test_log_parser.py"]
    # 关键断言：不出现 "from src.log_parser import parser"（会和 fixture 冲突 F811）
    assert "from src.log_parser import parser" not in out


def test_stitch_short_file_strict_match():
    """prefix 'parser' 不应误匹配 'log_parser.py'。"""
    from ast_compressor import stitch_multi_files

    original = {
        "src/log_parser.py": "class X: pass\n",
        "tests/test_a.py": (
            "def parser():\n"
            "    return object()\n\n\n"
            "def test_x():\n"
            "    parser().parse('x')\n"
        ),
    }
    fixed = {
        "tests/test_a.py": (
            "def parser():\n"
            "    return object()\n\n\n"
            "def test_x():\n"
            "    p = parser()\n"
            "    assert p is not None\n"
        )
    }
    res = stitch_multi_files(original, fixed)
    out = res["tests/test_a.py"]
    # 不应自动加 from src.log_parser import parser
    assert "from src.log_parser import parser" not in out


def test_stitch_delete_marker_removes_old_test():
    """### DELETE: <symbol> 应删除原文件顶层函数。"""
    from ast_compressor import stitch_multi_files

    original = {
        "tests/test_x.py": (
            "def test_old_bad():\n"
            "    assert False\n\n\n"
            "def test_keep():\n"
            "    assert True\n"
        )
    }
    fixed = {
        "tests/test_x.py": (
            "### DELETE: test_old_bad\n"
            "def test_new():\n"
            "    assert 1 + 1 == 2\n"
        )
    }
    res = stitch_multi_files(original, fixed)
    out = res["tests/test_x.py"]

    assert "test_old_bad" not in out, "被 DELETE 标记的旧测试应被删除"
    assert "def test_keep" in out, "未受影响的旧测试应保留"
    assert "def test_new" in out, "新增测试应被缝合"


def test_stitch_replace_wins_over_delete():
    """既 DELETE 又提供同名新定义时，以新定义为准。"""
    from ast_compressor import stitch_multi_files

    original = {
        "tests/test_x.py": (
            "def test_foo():\n"
            "    assert False\n"
        )
    }
    fixed = {
        "tests/test_x.py": (
            "### DELETE: test_foo\n"
            "def test_foo():\n"
            "    assert True\n"
        )
    }
    res = stitch_multi_files(original, fixed)
    out = res["tests/test_x.py"]

    assert out.count("def test_foo") == 1, "同名不应重复定义"
    assert "assert True" in out
    assert "assert False" not in out