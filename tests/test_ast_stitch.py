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
