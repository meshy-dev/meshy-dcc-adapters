"""Exact package versions and the Core range check, on the standard library alone.

``mayapy`` does not reliably ship ``packaging``, and the Maya module carries only
this adapter and ``meshy_dcc_core``, so the version self-check and the install
flow cannot import it. This is not a general specifier implementation: the only
range this adapter checks is its own stable ``>= minimum, < maximum`` Core
contract. Exact versions keep PEP 440 parsing, normalization and ordering
(epoch, pre/post/dev and local segments included) so comparisons agree with
what ``pip`` resolved.

Keep this module importable on Python 3.7 without Maya or ``meshy_dcc_core``.
"""

from __future__ import annotations

import re
from functools import total_ordering

# Full-match the PEP 440 public grammar plus an optional local segment; never
# pull a numeric prefix out of arbitrary text. Spelling variants are normalized
# below.
_EXACT = re.compile(
    r"v?(?:(?P<epoch>[0-9]+)!)?(?P<release>[0-9]+(?:\.[0-9]+)*)"
    r"(?:[-_.]?(?P<pre>alpha|beta|preview|pre|rc|a|b|c)[-_.]?(?P<pre_n>[0-9]+)?)?"
    r"(?:(?:-(?P<post_implicit>[0-9]+))|(?:[-_.]?(?P<post>post|rev|r)[-_.]?(?P<post_n>[0-9]+)?))?"
    r"(?:[-_.]?(?P<dev>dev)[-_.]?(?P<dev_n>[0-9]+)?)?"
    r"(?:\+(?P<local>[a-z0-9]+(?:[-_.][a-z0-9]+)*))?",
    re.IGNORECASE | re.ASCII,
)
_PRE_LABEL = {"alpha": "a", "a": "a", "beta": "b", "b": "b", "c": "rc", "pre": "rc", "preview": "rc", "rc": "rc"}


class InvalidVersion(ValueError):
    """The whole input is not a PEP 440 version."""


@total_ordering
class Version:
    """One exact PEP 440 version, ordered and compared as ``pip`` does."""

    def __init__(self, value):
        match = _EXACT.fullmatch(value.strip()) if isinstance(value, str) else None
        if match is None:
            raise InvalidVersion("Invalid version: %r" % (value,))
        fields = match.groupdict()
        self.epoch = int(fields["epoch"] or 0)
        self.release = tuple(int(part) for part in fields["release"].split("."))
        self.pre = (_PRE_LABEL[fields["pre"].lower()], int(fields["pre_n"] or 0)) if fields["pre"] else None
        if fields["post_implicit"] is not None:
            self.post = int(fields["post_implicit"])
        elif fields["post"]:
            self.post = int(fields["post_n"] or 0)
        else:
            self.post = None
        self.dev = int(fields["dev_n"] or 0) if fields["dev"] else None
        self.local = (
            tuple(int(part) if part.isdigit() else part.lower() for part in re.split(r"[-_.]", fields["local"]))
            if fields["local"]
            else ()
        )

        release = list(self.release)
        while release and release[-1] == 0:
            release.pop()
        # A bare dev release sorts before every prerelease of its release; a
        # final (or post-only) release sorts after all of them.
        if self.pre:
            pre_key = (0, ("a", "b", "rc").index(self.pre[0]), self.pre[1])
        elif self.dev is not None and self.post is None:
            pre_key = (-1,)
        else:
            pre_key = (1,)
        self._key = (
            self.epoch,
            tuple(release),
            pre_key,
            (0,) if self.post is None else (1, self.post),
            (1,) if self.dev is None else (0, self.dev),
            # No local segment sorts first; numeric parts sort after alphanumeric ones.
            tuple((1, part) if isinstance(part, int) else (0, part) for part in self.local),
        )

    @property
    def is_prerelease(self):
        return self.pre is not None or self.dev is not None

    def __str__(self):
        value = ("%d!" % self.epoch if self.epoch else "") + ".".join(map(str, self.release))
        if self.pre:
            value += "%s%d" % self.pre
        if self.post is not None:
            value += ".post%d" % self.post
        if self.dev is not None:
            value += ".dev%d" % self.dev
        if self.local:
            value += "+" + ".".join(map(str, self.local))
        return value

    def __repr__(self):
        return "<Version(%r)>" % str(self)

    def __eq__(self, other):
        return self._key == other._key if isinstance(other, Version) else NotImplemented

    def __lt__(self, other):
        return self._key < other._key if isinstance(other, Version) else NotImplemented

    def __hash__(self):
        return hash(self._key)


class StableReleaseRange:
    """``>= minimum, < maximum`` over stable releases only.

    Every pre- and dev-release is outside the range, including ones between the
    bounds, which is what ``SpecifierSet(...).contains(v)`` did for these bounds.
    """

    def __init__(self, minimum, maximum):
        self.minimum, self.maximum = Version(minimum), Version(maximum)
        if any(bound.is_prerelease or bound.local for bound in (self.minimum, self.maximum)):
            raise ValueError("Range bounds must be stable public versions")
        if not self.minimum < self.maximum:
            raise ValueError("Range bounds must increase")

    def __contains__(self, value):
        try:
            version = value if isinstance(value, Version) else Version(value)
        except InvalidVersion:
            return False
        return not version.is_prerelease and self.minimum <= version < self.maximum

    def __str__(self):
        return ">=%s,<%s" % (self.minimum, self.maximum)


def canonicalize_name(value):
    """Normalize a distribution name (PEP 503), not an import name."""
    return re.sub(r"[-_.]+", "-", value).lower()
