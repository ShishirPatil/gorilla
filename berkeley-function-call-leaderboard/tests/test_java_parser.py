import pytest

from bfcl_eval.model_handler.parser.java_parser import parse_java_function_call


@pytest.mark.parametrize("city", ["Paris", "München", "東京", "🌍"])
def test_multibyte_literal_preserves_following_argument(city):
    call = f'geo.search(city="{city}", limit=3);'
    assert parse_java_function_call(call) == [
        {"geo.search": {"city": city, "limit": "3"}}
    ]


def test_unicode_identifiers_and_nested_literal():
    call = "通知.发送(内容=new Label(\"確認\", 1), marker='好');"
    assert parse_java_function_call(call) == [
        {"通知.发送": {"内容": 'new Label("確認", 1)', "marker": "好"}}
    ]


def test_comment_before_call_does_not_change_decoding():
    call = 'JNIBridge.setLauncherInfo(launcher="/usr/local/bin/dbeaver", name="DBeaverLauncher");'
    assert parse_java_function_call("/* 启动 */ " + call) == parse_java_function_call(
        call
    )


def test_duplicate_argument_after_multibyte_literal_is_still_rejected():
    with pytest.raises(Exception, match="Multiple arguments with the same name"):
        parse_java_function_call('geo.search(city="東京", city="Paris");')
