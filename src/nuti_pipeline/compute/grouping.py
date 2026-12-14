"""묶음 구성 (Java BrandGrouping, brand.md 조회표 3) — 영양성분DB 행을 묶음(group_key)으로 나누고 묶음마다 대표 행을 정한다.

- 이미 묶음이 정해진 food_cd 는 바꾸지 않는다. 매번 다시 묶으면 제품명이 조금 바뀔 때 다른 묶음으로 옮겨 가
  묶음 키에 걸린 쿠팡 보정 · 11-12 고침이 풀린다.
- 새 food_cd 는 제품명 · 제조사 · 총내용량(FOOD_NM_KR, MAKER_NM, Z10500)이 같은 기존 묶음에 넣는다.
  없으면 새 묶음 — 키는 세 값의 sha256 앞 16자리 (겹치면 #번호를 붙여 다시).
- 대표 행: 저장된 대표가 지금도 있으면 그 행, 없으면 묶음에서 가장 작은 food_cd.

계산은 SQLite 표(members)에서 한다 — 32만 행의 묶음 지도를 파이썬 dict 로 들고 있지 않으려고 (서버 메모리 909MB).
build 는 계산용 임시 파일의 members 표를 쓰고, assign() 은 같은 계산을 메모리 안 SQLite 로 돌려 dict 로 돌려준다(테스트 · 작은 입력).
"""
from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Callable, Container, Iterable, Iterator, Mapping
from dataclasses import dataclass, field

from .rules import norm


@dataclass(frozen=True, slots=True)
class Stored:
    group_key: str
    representative: bool


@dataclass(frozen=True, slots=True)
class Member:
    food_cd: str
    name: str | None
    maker: str | None
    weight: str | None


@dataclass(frozen=True, slots=True)
class Assigned:
    """새로 정한 묶음 한 줄 — 저장할 것."""
    food_cd: str
    group_key: str
    representative: bool


@dataclass
class GroupingResult:
    group_of: dict[str, str] = field(default_factory=dict)            # food_cd → group_key
    representative_of: dict[str, str] = field(default_factory=dict)   # group_key → 대표 food_cd
    assigned: list[Assigned] = field(default_factory=list)


def triple(m: Member) -> str:
    return norm(m.name) + "\x1f" + norm(m.maker) + "\x1f" + norm(m.weight)


def new_key(t: str, used: Container[str]) -> str:
    """sha256 앞 16자리. 이미 쓰는 키와 겹치면 뒤에 번호를 붙여 다시."""
    i = 0
    while True:
        k = hashlib.sha256((t if i == 0 else f"{t}#{i}").encode("utf-8")).hexdigest()[:16]
        if k not in used:
            return k
        i += 1


MEMBERS_SCHEMA = """
CREATE TABLE members (
    food_cd     TEXT PRIMARY KEY,
    triple      TEXT NOT NULL,              -- triple(): 제품명 · 제조사 · 총내용량을 정규화해 이은 것
    stored_key  TEXT,                       -- 저장된 묶음 키 (없으면 새 행)
    stored_rep  INTEGER NOT NULL DEFAULT 0, -- 저장된 대표 행인가
    group_key   TEXT,                       -- assign_members 가 채운다
    new_rep     INTEGER NOT NULL DEFAULT 0  -- 새 묶음의 대표인가 (assign_members 가 채운다)
) WITHOUT ROWID;
"""

# 묶음마다 대표 행 — 저장된 대표 · 새 묶음 대표 중 가장 작은 food_cd, 없으면 묶음에서 가장 작은 food_cd
REPRESENTATIVES = ("SELECT group_key, COALESCE(MIN(CASE WHEN stored_rep = 1 OR new_rep = 1 THEN food_cd END), MIN(food_cd)) "
                   "AS rep FROM members GROUP BY group_key")


def member_row(m: Member, stored: Stored | None) -> tuple[str, str, str | None, int]:
    """members 표 한 줄 (food_cd, triple, stored_key, stored_rep)."""
    return (m.food_cd, triple(m), stored.group_key if stored is not None else None,
            int(stored.representative) if stored is not None else 0)


class _Used:
    """이미 쓰는 묶음 키 = 저장된 키(key_taken) + 이번에 쓰기로 한 키(triple_group 표)."""

    def __init__(self, conn: sqlite3.Connection, key_taken: Callable[[str], bool]) -> None:
        self.conn = conn
        self.key_taken = key_taken

    def __contains__(self, key: str) -> bool:
        return self.key_taken(key) or self.conn.execute(
            "SELECT 1 FROM triple_group WHERE group_key = ? LIMIT 1", (key,)).fetchone() is not None


def assign_members(conn: sqlite3.Connection, key_taken: Callable[[str], bool]) -> None:
    """members 표의 group_key · new_rep 를 채운다. key_taken(키): 저장된 묶음 중 그 키를 쓰는 것이 있는가.
    1) 저장된 행은 저장된 키. 세 값 → 묶음 지도는 food_cd 순서로 먼저 본 것
    2) 새 행은 food_cd 순서로, 같은 세 값의 묶음에 넣거나 새 묶음 (새 묶음을 만든 행이 대표)"""
    conn.execute("CREATE TABLE triple_group (triple TEXT PRIMARY KEY, group_key TEXT NOT NULL) WITHOUT ROWID")
    conn.execute("CREATE INDEX ix_triple_group_key ON triple_group(group_key)")
    conn.execute("CREATE TABLE new_member (food_cd TEXT PRIMARY KEY, group_key TEXT NOT NULL, rep INTEGER NOT NULL) "
                 "WITHOUT ROWID")
    conn.execute("UPDATE members SET group_key = stored_key WHERE stored_key IS NOT NULL")
    conn.execute("INSERT OR IGNORE INTO triple_group(triple, group_key) "
                 "SELECT triple, stored_key FROM members WHERE stored_key IS NOT NULL ORDER BY food_cd")
    used = _Used(conn, key_taken)
    batch: list[tuple[str, str, int]] = []
    for food_cd, t in conn.execute("SELECT food_cd, triple FROM members WHERE stored_key IS NULL ORDER BY food_cd"):
        row = conn.execute("SELECT group_key FROM triple_group WHERE triple = ?", (t,)).fetchone()
        if row is not None:
            batch.append((food_cd, row[0], 0))
        else:
            g = new_key(t, used)
            conn.execute("INSERT INTO triple_group(triple, group_key) VALUES (?, ?)", (t, g))
            batch.append((food_cd, g, 1))
        if len(batch) >= 5_000:
            conn.executemany("INSERT INTO new_member(food_cd, group_key, rep) VALUES (?,?,?)", batch)
            batch.clear()
    conn.executemany("INSERT INTO new_member(food_cd, group_key, rep) VALUES (?,?,?)", batch)
    conn.execute("UPDATE members SET (group_key, new_rep) = (SELECT n.group_key, n.rep FROM new_member n "
                 "WHERE n.food_cd = members.food_cd) WHERE stored_key IS NULL")
    conn.execute("CREATE INDEX ix_members_group ON members(group_key)")
    conn.execute("DROP TABLE new_member")
    conn.execute("DROP TABLE triple_group")
    conn.commit()


def assigned_rows(conn: sqlite3.Connection) -> Iterator[Assigned]:
    """새로 정한 묶음 (food_cd 순서) — 저장할 것."""
    for food_cd, g, rep in conn.execute("SELECT food_cd, group_key, new_rep FROM members WHERE stored_key IS NULL "
                                        "ORDER BY food_cd"):
        yield Assigned(food_cd, g, bool(rep))


def assign(members: Iterable[Member], stored: Mapping[str, Stored]) -> GroupingResult:
    """members 를 묶는다 (assign_members 를 메모리 안 SQLite 로 돌린 결과를 dict 로)."""
    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(MEMBERS_SCHEMA)
        conn.executemany("INSERT OR REPLACE INTO members(food_cd, triple, stored_key, stored_rep) VALUES (?,?,?,?)",
                         (member_row(m, stored.get(m.food_cd)) for m in members))
        lookup = getattr(stored, "has_group_key", None)
        if lookup is None:
            keys = {s.group_key for s in stored.values()}
            lookup = keys.__contains__
        assign_members(conn, lookup)
        group_of = dict(conn.execute("SELECT food_cd, group_key FROM members"))
        rep_of = dict(conn.execute(REPRESENTATIVES))
        return GroupingResult(group_of, rep_of, list(assigned_rows(conn)))
    finally:
        conn.close()
