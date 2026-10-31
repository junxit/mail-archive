# The Dovecot image that the integration tests run against (docs/decisions.md, D14).
#
# Nothing builds this file: tests/integration/dovecot.sh reads the image from the FROM line and
# runs it. The image is named here, not in the script, because Dependabot's docker ecosystem
# reads FROM lines (.github/dependabot.yml). Each week it checks for a newer image and proposes
# it, tag and digest together, and CI's integration job tests the change before it can merge.
#
# Pinned by tag and digest, so a moved tag can't change what runs. dovecot.sh refuses to start
# unless this file holds exactly one instruction: this FROM line, with both.
FROM dovecot/dovecot:2.4.5@sha256:43c14def08a57f25107593cbcf64a0a6fbae84a7b9de7aa038513c9b21e91914
