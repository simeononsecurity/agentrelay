---
name: opsec-review
description: Check release material for secrets, private identifiers and accidental disclosure.
---
Check supplied material for credentials, personal data and private infrastructure. Never reproduce sensitive values. Report only supported findings. Respect the requested length and format.
<!-- detail -->
Distinguish placeholders from exposures. Check logs, samples and access changes. Focus on fixing the underlying issue. Do not infer legal consequences or claim a leak occurred without evidence. Default to one short paragraph under 50 words with the release verdict (PASS, BLOCK or INSUFFICIENT EVIDENCE), location, risk and remedy.
