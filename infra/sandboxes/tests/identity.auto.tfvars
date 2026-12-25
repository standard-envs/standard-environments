# The owner's identities come from TF_VAR_* (.env.local.example); tests use a stand-in.
launcher_token_creators = ["user:operator@example.com"]
alert_email             = "ops@example.com"
# As Deploy passes an unset secret.
sandbox_egress_alarm_bytes = ""
sandbox_egress_stop_bytes  = ""
