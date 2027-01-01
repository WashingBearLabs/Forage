"""The egress conformance gate: registry, stand-in runner and completeness check.

Never in the image (``.dockerignore`` excludes ``scripts/``). The container mounts
this directory at ``/conformance/scripts``; the CI runner runs the stdlib-only
modules (``registry``, ``check_tokens``, ``netns`` and the later runner-side
checks) with ``python3 -E -s -m scripts.egress_conformance.<module>`` from the
checkout root.
"""
