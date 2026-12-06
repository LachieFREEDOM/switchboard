from sb.ledger import classify_failure

def test_model_output_quoting_tos_is_not_disabled():
    raw = "Summary of DeepSeek Terms of Service ... possible violations of our Terms of Service"
    assert classify_failure("grok stopReason=cancelled\n" + raw, "grok stopReason=cancelled") == "error"

def test_real_tos_detail_still_disables():
    d = "Eligibility check failed: PERMISSION_DENIED disabled for violation of Terms of Service"
    assert classify_failure(d + "\n", d) == "disabled"

def test_legacy_single_arg_unchanged():
    assert classify_failure("account has been suspended") == "disabled"
