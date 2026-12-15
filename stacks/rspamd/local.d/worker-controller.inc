# Controller worker: native /metrics (OpenMetrics) on port 11334.
# The scan worker on 11333 is not published. Compose publishes 11334
# on the host's loopback only.
#
# A published port arrives from the docker bridge, not from the
# container's own 127.0.0.1, so it is outside the image secure_ip list.
# The shipped placeholder is refused for those clients. When
# RSPAMD_CONTROLLER_PASSWORD is set (the RSPAMD_ prefix is stripped),
# the line below inserts it. Unset or empty leaves the placeholder, and
# the host scrape is rejected until the operator sets one.
# The value is placed inside quotes. Use `openssl rand -hex 32` so it
# contains no quotes, backslashes, or newlines. One controller password
# also authorizes privileged commands. It is not the scan header.
enabled = true;
{%- set field = "password" %}
{%- if env.CONTROLLER_PASSWORD and env.CONTROLLER_PASSWORD ~= "" %}
{= field .. ' = "' .. env.CONTROLLER_PASSWORD .. '";' =}
{%- endif %}
