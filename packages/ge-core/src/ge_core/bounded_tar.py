"""Tar headers read with a cap: tarfile holds a PAX or GNU long-name header whole in
memory before it yields a member, so its size is checked first."""

from __future__ import annotations

import tarfile
from dataclasses import dataclass
from typing import ClassVar, NoReturn

#: tarfile reads a PAX or GNU long-name header whole; real ones hold a path or two.
MAX_TAR_HEADER_BYTES = 1024 * 1024
#: Headers one member may carry (a PAX record and a GNU long name or link, in practice).
MAX_TAR_HEADER_CHAIN = 8

_EXTENDED_HEADERS = (
    tarfile.GNUTYPE_LONGNAME,
    tarfile.GNUTYPE_LONGLINK,
    tarfile.XHDTYPE,
    tarfile.XGLTYPE,
    tarfile.SOLARIS_XHDTYPE,
)


class TarHeadersTooLarge(Exception):
    """An archive's extended headers passed the caps; nothing past them was read."""


@dataclass
class _HeaderBudget:
    """Extended-header bytes read so far: global ones for the whole stream, local
    ones since the last member, since tarfile holds both in memory."""

    global_bytes: int = 0
    local_bytes: int = 0
    local_count: int = 0


class BoundedTarInfo(tarfile.TarInfo):
    """A tar header that refuses extended headers past the caps before reading them;
    a subclass names the exception raised and what the archive is called."""

    refusal: ClassVar[type[Exception]] = TarHeadersTooLarge
    subject: ClassVar[str] = "archive"

    @classmethod
    def charge(cls, cost: int) -> None:
        """Count *cost* header bytes against a caller's budget; none by default."""

    def _refuse_sparse(self, *_args: object) -> NoReturn:
        """tarfile reads a sparse map without bound; no task needs one."""
        raise self.refusal(f"{self.subject} holds a sparse member; refused")

    # Every way tarfile reads a sparse map: PAX 0.0, 0.1 and 1.0, and old GNU.
    _proc_gnusparse_00 = _proc_gnusparse_01 = _proc_gnusparse_10 = _refuse_sparse
    _proc_sparse = _refuse_sparse

    def _apply_pax_info(self, pax_headers: dict[str, str], *args: object) -> None:
        """Refuse any `GNU.sparse.*` key, then apply the PAX record as tarfile does."""
        if any(key.startswith("GNU.sparse.") for key in pax_headers):
            self._refuse_sparse()
        super()._apply_pax_info(pax_headers, *args)  # type: ignore[misc]

    def _proc_member(self, tarfile_: tarfile.TarFile) -> tarfile.TarInfo:
        """Charge an extended header to its budget, then parse as tarfile does."""
        budget = tarfile_.__dict__.setdefault("_ge_header_budget", _HeaderBudget())
        if self.type == tarfile.GNUTYPE_SPARSE:
            self._refuse_sparse()
        cost = tarfile.BLOCKSIZE + self.size
        if self.type in _EXTENDED_HEADERS:
            self.charge(cost)
        if self.type == tarfile.XGLTYPE:
            budget.global_bytes += cost
            over = budget.global_bytes > MAX_TAR_HEADER_BYTES
        elif self.type in _EXTENDED_HEADERS:
            budget.local_bytes += cost
            budget.local_count += 1
            over = (
                budget.local_bytes > MAX_TAR_HEADER_BYTES
                or budget.local_count > MAX_TAR_HEADER_CHAIN
            )
        else:
            budget.local_bytes = budget.local_count = 0
            over = False
        if budget.local_count > MAX_TAR_HEADER_CHAIN:
            raise self.refusal(
                f"{self.subject} has a member with more than {MAX_TAR_HEADER_CHAIN} "
                "tar headers; refused"
            )
        if over:
            cap = MAX_TAR_HEADER_BYTES
            raise self.refusal(
                f"{self.subject}'s tar headers pass {cap} bytes; refused"
            )
        return super()._proc_member(tarfile_)  # type: ignore[misc]
