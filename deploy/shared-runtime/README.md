# Shared runtime templates

See [deployment guide](../README.md). These optional Linux service templates use `/opt/soxl-research-terminal` as an example installation path. Change it before installation. No prior operator state or migration evidence is included.

The guardian and clients share `%t/stock-assistant-broker`. The guardian readiness check does not submit orders. Start ordering alone does not activate the guardian: configure and check it explicitly. Preserve the private directory permissions, bounded readiness check and graceful shutdown policy when adapting the templates.
