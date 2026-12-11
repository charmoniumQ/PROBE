PROBE is not a security scanner.

However, PROBE's provenance enables many security scanners in several ways.

One could export a minimal container image and scan the whole image with:
- trivy
- grype
- fossa
- sonar
- mend

One could export a minimal container image and scan every Python source code file contained (including or excluding dependencies) with:
- bandit
- ruff
- ty
- semgrep
- SonarQube code
- Snyk code
- SonarLint
- CodeQL
- Checkmarx
- Fortify

Export requirements.txt and scan dependencies with:
- safetycli.com
- pysentry
- pip-audit

Deduplicate with an ASPM such as:
- DefectDojo
