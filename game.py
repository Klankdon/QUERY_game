"""QUERY: The Query That Saved The World -- main game (v0.7)

    python game.py                    # DEV mode (default; SQLite)
    python game.py --realm staging    # STAGING only (MariaDB rules)
    python game.py --realm prod       # PROD only (Postgres rules)
    python game.py --all              # DEV -> STAGING -> PROD progression
    python game.py --fresh            # wipe all save files before starting

v0.7 -- "make the loop close":

  * Pre-query preview. As you type a WHERE clause, the tiles / mobs /
    terminals that your query would target light up in the world. Every
    keystroke is feedback. This is the teaching engine.

  * Post-query world events. When a mob dies, it fades on its tile instead
    of vanishing from a counter. When a corrupted tile is mended, it sparks.

  * Consequences, not gates. DDL is permitted. Dropping a critical table
    does not crash the game: the world enters a degraded state, the HUD
    shows SCHEMA DAMAGE, and the recovery prompt tells you what to type
    to fix it. Type RECOVER for the column lists. Rebuild by hand.

  * Portable clamping. try_move no longer uses MIN(x, y) (SQLite-only);
    it clamps in Python, so your own movement survives the PROD realm.

  * Corrupted tiles redrawn. The absence is dark substrate with faint
    phase-offset traces, not a pulsing magenta border. Fewer pixels, not
    more -- that is the premise, now actually on screen.

  * Terminal glow. Terminals cast a cyan additive halo onto their tile
    and their neighbours. You can navigate by terminal-glow alone.

Single-realm mode (--realm X) audits against your own realm's rules. In
--all mode MIGRATE audits against the next realm; MIGRATE CONFIRM crosses.
"""
import argparse
import os
import random
import sys
from collections import deque
from dataclasses import dataclass

import pygame
import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

import map_gen
from db import (
    CONSTRUCTS, STATEMENT_KINDS, SCHEMA_COLUMNS, GRACEFUL_HINTS,
    TIER_NAMES, MIGRATION_UNLOCK_LEVEL,
    SCREEN_WIDTH, SCREEN_HEIGHT, FPS,
    GRID_SIZE, GRID_ORIGIN_X, GRID_ORIGIN_Y,
    COLOR_BG, COLOR_TEXT, COLOR_MUTED, COLOR_ACCENT,
    COLOR_DANGER, COLOR_WARN, COLOR_PANEL, MANA_PER_STEP,
    detect_constructs, detect_dialect_hazards, check_strictness,
)


MOB_TEMPLATES = [
    {"name": "Rogue_Daemon_v1", "hp": 50, "armor_class": 12,
     "weakness": "LIGHTNING", "tier": 1},
    {"name": "Glitch_Crawler",  "hp": 30, "armor_class":  8,
     "weakness": "FIRE",      "tier": 1},
    {"name": "Subnet_Stalker",  "hp": 75, "armor_class": 15,
     "weakness": "COLD",      "tier": 2},
    {"name": "Null_Wraith",     "hp": 90, "armor_class": 16,
     "weakness": "LIGHTNING", "tier": 3},
]

# ---------------------------------------------------- schema recovery
# If a critical table is dropped, the world still runs -- but degraded.
# The recovery prompt tells the player what columns are needed; they
# adapt the DDL to their realm. That *is* the lesson.
CRITICAL_TABLES = {
    "world_map": "id, seed, width, height, spawn_x, spawn_y",
    "rooms": "id, template, name, x, y, w, h, tier, corrupted, "
             "visited, terminal_id",
    "terminals": "id, room_id, x, y, kind, prompt, requires_constructs, "
                 "solved",
    "map_tiles": "x, y, tile_type, room_id",
    "player_state": "id, handle, level, hp, max_hp, mana, max_mana, "
                    "position_x, position_y, zone_tier",
    "spellbook": "id, name, query, mana_cost, hotbar_slot, times_cast, "
                 "dialect_written, created_at",
    "inventory": "id, item_name, rarity, slot_type",
    "hostile_mobs": "id, name, hp, armor_class, elemental_weakness, "
                    "position_x, position_y",
}

# DDL kinds we let through -- "let them break it".
EXTRA_STATEMENT_KINDS = (exp.Create, exp.Drop, exp.Alter)


def _statement_kinds():
    """Extend whatever db.STATEMENT_KINDS allowed with DDL. Degrade
    gracefully if STATEMENT_KINDS is not iterable for some reason."""
    try:
        return tuple(STATEMENT_KINDS) + EXTRA_STATEMENT_KINDS
    except TypeError:
        return (exp.Select, exp.Insert, exp.Update, exp.Delete,
                exp.Create, exp.Drop, exp.Alter)


PERMITTED_KINDS = _statement_kinds()


def WALL_HEIGHT_FACE(_sx, _sy):
    return map_gen.WALL_HEIGHT


# --------------------------------------------------------- fade events
@dataclass
class FadeEvent:
    """A dying mob ghost or a mending-tile spark. Lives in the Y-sort
    queue until its timer expires."""
    x: int
    y: int
    kind: str          # "mob" | "mend"
    started: int       # ms
    duration: int = 550


class QueryGameEngine:
    MAX_ROWS = 200

    # ---------------------------------------------- construction
    def __init__(self, adapter, mode="single"):
        pygame.init()
        self.screen = pygame.display.set_mode((SCREEN_WIDTH, SCREEN_HEIGHT))
        pygame.display.set_caption(
            "QUERY: The Query That Saved The World [v0.7]")
        self.clock = pygame.time.Clock()
        pygame.key.set_repeat(320, 35)

        self.font_large = pygame.font.SysFont("Courier New", 20, bold=True)
        self.font_small = pygame.font.SysFont("Courier New", 14)

        self.mode = mode
        self.adapter = adapter
        needs_init = (
            not os.path.exists(adapter.file_path)
            or os.path.getsize(adapter.file_path) == 0
        )
        self.conn = adapter.connect(reinitialize=False)
        self.cursor = self.conn.cursor()
        if needs_init:
            adapter.init_schema(self.conn)
        adapter.post_connect(self.conn)

        # world first
        self.world = self._world_init_or_load()
        self.cam_x = 0
        self.cam_y = 0
        self._last_terminal_id = None
        self._mouse_held = False
        self._move_target = None
        self._next_step_ms = 0
        self.MOVE_STEP_MS = 110

        # player / session
        self.player = {}
        self.mobs = []
        self.hotbar = {}
        self.pending_bind = None
        self.current_input = ""
        self.console = []
        self._migrations_announced = set()

        # v0.7 -- preview, fades, schema health
        self._preview_mobs = set()      # {(x, y)} tiles that would be hit
        self._preview_tiles = set()     # {(x, y)}
        self._preview_count = 0
        self._preview_input = ""        # last input we computed preview for
        self._fades = []                # list[FadeEvent]
        self._glow_cache = {}
        self._trace_cache = {}
        self._schema_damaged = set()    # table names currently missing

        self.refresh_state()
        self.refresh_hotbar()

        modes = "progression" if mode == "all" else "single-realm"
        self.log(f"[SYSTEM] QUERY OS v1.6.0 :: {adapter.name} / "
                 f"{adapter.dialect} ({modes})", COLOR_MUTED)
        self.log(f"[SYSTEM] World seed {self.world.seed} :: "
                 f"{self.world.width}x{self.world.height} tiles", COLOR_MUTED)
        self.log(f"[SYSTEM] Strictness: {self._rules_summary(adapter)}",
                 COLOR_MUTED)
        self.log("[SYSTEM] Type a query to cast. SELECT is where you begin.",
                 COLOR_ACCENT)
        self.log("[SYSTEM] Try typing an UPDATE. Watch the world respond as "
                 "you write the WHERE clause.", COLOR_MUTED)

        self.load_assets()

    # ------------------------------------------ schema helpers
    def _existing_tables(self):
        present = set()
        for tbl in CRITICAL_TABLES:
            try:
                self.cursor.execute(f"SELECT 1 FROM {tbl} LIMIT 1")
                self.cursor.fetchone()
                present.add(tbl)
            except Exception:
                try:
                    self.conn.rollback()
                except Exception:
                    pass
        return present

    def _schema_audit(self):
        """Run after DDL. Record what's broken; log the recovery hint."""
        present = self._existing_tables()
        missing = set(CRITICAL_TABLES.keys()) - present
        if missing == self._schema_damaged:
            return
        newly_lost = missing - self._schema_damaged
        newly_back = self._schema_damaged - missing
        self._schema_damaged = missing
        for tbl in sorted(newly_lost):
            self.log(f"[SCHEMA LOSS] {tbl} has been unmade. The world will "
                     f"not fully function until it is rebuilt.", COLOR_DANGER)
            self.log(f"    columns needed: {CRITICAL_TABLES[tbl]}",
                     COLOR_MUTED)
            self.log(f"    type RECOVER {tbl} for a starting DDL pattern.",
                     COLOR_ACCENT)
        for tbl in sorted(newly_back):
            self.log(f"[SCHEMA] {tbl} restored. The world breathes again.",
                     COLOR_ACCENT)

    def _note_schema_error(self, table, exc):
        """Log once per table per session that an operation failed because
        the table is gone. Don't spam."""
        key = f"__err_{table}"
        if key in self._schema_damaged:
            return
        self._schema_damaged.add(key)
        self.log(f"[SCHEMA] {table} is unavailable: {exc}", COLOR_DANGER)
        self.log(f"    Rebuild it with CREATE TABLE. Type RECOVER {table} "
                 f"to see the columns.", COLOR_MUTED)

    def _recovery_report(self):
        if not self._schema_damaged:
            self.log("[RECOVER] No schema damage detected.", COLOR_ACCENT)
            return
        missing = sorted(t for t in self._schema_damaged
                         if not t.startswith("__err_"))
        self.log(f"[RECOVER] {len(missing)} table(s) missing.", COLOR_WARN)
        for tbl in missing:
            self.log(f"  {tbl}  -> columns: {CRITICAL_TABLES.get(tbl, '?')}",
                     COLOR_MUTED)
        self.log("[RECOVER] Type RECOVER <table> for a starter DDL.", COLOR_ACCENT)

    def _recovery_hint(self, table):
        table = table.strip().strip(";")
        if table not in CRITICAL_TABLES:
            self.log(f"[RECOVER] Unknown table: {table}", COLOR_WARN)
            return
        cols = CRITICAL_TABLES[table]
        self.log(f"[RECOVER] {table} needs columns: {cols}", COLOR_MUTED)
        self.log(f"  DEV (SQLite) example:", COLOR_MUTED)
        self.log(f"  CREATE TABLE {table} ({cols});", COLOR_ACCENT)
        self.log("  Other realms: adapt types (SERIAL/AUTO_INCREMENT) as "
                 "your dialect requires.", COLOR_MUTED)

    # ------------------------------------------- world persistence
    def _world_init_or_load(self):
        try:
            self.cursor.execute("SELECT COUNT(*) FROM world_map")
            empty = self.cursor.fetchone()[0] == 0
        except Exception:
            empty = True
        if empty:
            world = map_gen.generate()
            self._persist_world(world)
            self._spawn_mobs(world)
        else:
            world = self._load_world()
            if not world:
                world = map_gen.generate()
                self._persist_world(world)
                self._spawn_mobs(world)
        return world

    def _persist_world(self, world):
        try:
            self.cursor.execute(
                "INSERT INTO world_map (id, seed, width, height, spawn_x, "
                "spawn_y) VALUES (1, ?, ?, ?, ?, ?)",
                (world.seed, world.width, world.height,
                 world.spawn_x, world.spawn_y),
            )
            for r in world.rooms:
                self.cursor.execute(
                    "INSERT INTO rooms (id, template, name, x, y, w, h, tier, "
                    "corrupted, visited, terminal_id) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (r.id, r.template, r.name, r.x, r.y, r.w, r.h, r.tier,
                     int(r.corrupted), int(r.visited), r.terminal_id),
                )
            for t in world.terminals:
                self.cursor.execute(
                    "INSERT INTO terminals (id, room_id, x, y, kind, prompt, "
                    "requires_constructs, solved) VALUES (?, ?, ?, ?, ?, ?, ?, 0)",
                    (t.id, t.room_id, t.x, t.y, t.kind, t.prompt,
                     t.requires_constructs),
                )
            for y in range(world.height):
                for x in range(world.width):
                    r = world.room_at(x, y)
                    self.cursor.execute(
                        "INSERT INTO map_tiles (x, y, tile_type, room_id) "
                        "VALUES (?, ?, ?, ?)",
                        (x, y, world.tiles[y][x], r.id if r else None),
                    )
            self.cursor.execute(
                "UPDATE player_state SET position_x = ?, position_y = ?, "
                "zone_tier = ? WHERE id = 1",
                (world.spawn_x, world.spawn_y, 1),
            )
            self.conn.commit()
        except Exception as exc:
            self._note_schema_error("world persistence", exc)

    def _load_world(self):
        try:
            self.cursor.execute(
                "SELECT seed, width, height, spawn_x, spawn_y "
                "FROM world_map WHERE id = 1")
            row = self.cursor.fetchone()
        except Exception:
            return None
        if not row:
            return None
        seed, w, h, spawn_x, spawn_y = row

        tiles = [[map_gen.VOID for _ in range(w)] for _ in range(h)]
        try:
            self.cursor.execute("SELECT x, y, tile_type FROM map_tiles")
            for x, y, tt in self.cursor.fetchall():
                tiles[y][x] = tt
        except Exception:
            pass

        rooms = []
        try:
            self.cursor.execute(
                "SELECT id, template, name, x, y, w, h, tier, corrupted, "
                "visited, terminal_id FROM rooms ORDER BY id")
            for r in self.cursor.fetchall():
                rooms.append(map_gen.Room(
                    id=r[0], template=r[1], name=r[2], x=r[3], y=r[4],
                    w=r[5], h=r[6], tier=r[7], corrupted=bool(r[8]),
                    visited=bool(r[9]),
                    terminal_id=r[10] if r[10] is not None else -1,
                ))
        except Exception:
            pass

        terminals = []
        try:
            self.cursor.execute(
                "SELECT id, room_id, x, y, kind, prompt, requires_constructs, "
                "solved FROM terminals ORDER BY id")
            for t in self.cursor.fetchall():
                terminals.append(map_gen.Terminal(
                    id=t[0], room_id=t[1], x=t[2], y=t[3],
                    kind=t[4], prompt=t[5], requires_constructs=t[6],
                    solved=bool(t[7]),
                ))
        except Exception:
            pass

        return map_gen.WorldMap(seed=seed, width=w, height=h,
                                spawn_x=spawn_x, spawn_y=spawn_y,
                                tiles=tiles, rooms=rooms,
                                terminals=terminals)

    def _spawn_mobs(self, world):
        rng = random.Random(world.seed * 7 + 13)
        candidate_rooms = [r for r in world.rooms if r.id != 0]
        rng.shuffle(candidate_rooms)
        n = min(len(candidate_rooms), 4)
        placed = 0
        for room in candidate_rooms[:n]:
            for _attempt in range(20):
                tx = rng.randint(room.x, room.x + room.w - 1)
                ty = rng.randint(room.y, room.y + room.h - 1)
                if world.tile_at(tx, ty) != map_gen.FLOOR:
                    continue
                if world.terminal_at(tx, ty):
                    continue
                if tx == world.spawn_x and ty == world.spawn_y:
                    continue
                template = rng.choice(
                    [m for m in MOB_TEMPLATES if m["tier"] <= room.tier]
                    or [MOB_TEMPLATES[0]]
                )
                try:
                    self.cursor.execute(
                        "INSERT INTO hostile_mobs (name, hp, armor_class, "
                        "elemental_weakness, position_x, position_y) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (template["name"], template["hp"],
                         template["armor_class"], template["weakness"],
                         tx, ty),
                    )
                    placed += 1
                except Exception as exc:
                    self._note_schema_error("hostile_mobs", exc)
                    break
                break
        self.conn.commit()
        print(f"[MAP] seed {world.seed} :: {len(world.rooms)} rooms, "
              f"{len(world.terminals)} terminals, {placed} mobs placed")

    # ------------------------------------------- realm helpers
    @property
    def current_dialect(self):
        return self.adapter.dialect

    @property
    def current_rules(self):
        return self.adapter.rules

    @staticmethod
    def _rules_summary(adapter):
        r = adapter.rules
        active = []
        if r.only_full_group_by:
            active.append("ONLY_FULL_GROUP_BY")
        if r.strict_types:
            active.append("STRICT_TYPES")
        return ", ".join(active) if active else "none (permissive by design)"

    def _next_realm(self):
        if self.mode != "all":
            return None
        return self.adapter.tier + 1 if self.adapter.tier < 3 else None

    @staticmethod
    def _make_adapter(tier):
        if tier == 1:
            from sqlite_db import SQLiteAdapter
            return SQLiteAdapter("query_sqlite.db")
        if tier == 2:
            from maria_db import MariaDBAdapter
            return MariaDBAdapter("query_maria.db")
        from postgres_db import PostgresAdapter
        return PostgresAdapter("query_postgres.db")

    # ------------------------------------------ state access
    def refresh_state(self):
        try:
            self.cursor.execute(
                "SELECT level, hp, max_hp, mana, max_mana, position_x, "
                "position_y, zone_tier FROM player_state WHERE id = 1")
            row = self.cursor.fetchone()
            if row is not None:
                keys = ("level", "hp", "max_hp", "mana", "max_mana",
                        "position_x", "position_y", "zone_tier")
                self.player = dict(zip(keys, row))
        except Exception as exc:
            self._note_schema_error("player_state", exc)

        if not self.player:
            self.player = {
                "level": 1, "hp": 1, "max_hp": 1,
                "mana": 0, "max_mana": 1,
                "position_x": self.world.spawn_x,
                "position_y": self.world.spawn_y,
                "zone_tier": 1,
            }

        try:
            self.cursor.execute(
                "SELECT position_x, position_y, hp FROM hostile_mobs "
                "WHERE hp > 0")
            self.mobs = self.cursor.fetchall()
        except Exception:
            self.mobs = []

        room = self.world.room_at(
            self.player["position_x"], self.player["position_y"])
        if room and not room.visited:
            room.visited = True
            try:
                self.cursor.execute(
                    "UPDATE rooms SET visited = 1 WHERE id = ?", (room.id,))
                self.conn.commit()
            except Exception:
                pass
            self.log(f"[ENTER] {room.name} (tier {room.tier}"
                     f"{', corrupted' if room.corrupted else ''})",
                     COLOR_ACCENT)

        self._check_terminal_proximity()
        self._check_migration_stub()

    def _check_terminal_proximity(self):
        px, py = self.player["position_x"], self.player["position_y"]
        nearest = None
        for t in self.world.terminals:
            if t.solved:
                continue
            d = abs(t.x - px) + abs(t.y - py)
            if d <= 1:
                nearest = t
                break
        if nearest and nearest.id != self._last_terminal_id:
            self._last_terminal_id = nearest.id
            self.log(f"[TERMINAL] {nearest.kind.upper()}", COLOR_ACCENT)
            self.log(f"  {nearest.prompt}", COLOR_TEXT)
            if nearest.requires_constructs:
                self.log(f"  requires: {nearest.requires_constructs}",
                         COLOR_MUTED)
        elif nearest is None:
            self._last_terminal_id = None

    def refresh_hotbar(self):
        try:
            self.cursor.execute(
                "SELECT hotbar_slot, name FROM spellbook "
                "WHERE hotbar_slot IS NOT NULL")
            self.hotbar = dict(self.cursor.fetchall())
        except Exception:
            self.hotbar = {}

    def _living_mob_count(self):
        try:
            self.cursor.execute(
                "SELECT COUNT(*) FROM hostile_mobs WHERE hp > 0")
            return self.cursor.fetchone()[0]
        except Exception:
            return 0

    def _set_player(self, **fields):
        assignments = ", ".join(f"{k} = ?" for k in fields)
        try:
            self.cursor.execute(
                f"UPDATE player_state SET {assignments} WHERE id = 1",
                tuple(fields.values()),
            )
            self.conn.commit()
        except Exception as exc:
            self._note_schema_error("player_state", exc)

    def log(self, text, color=None):
        self.console.append((text, color if color is not None else COLOR_TEXT))
        if len(self.console) > 80:
            self.console.pop(0)

    # ------------------------------------------- migration
    def _check_migration_stub(self):
        nxt = self._next_realm()
        if nxt is None or nxt in self._migrations_announced:
            return
        if self.player.get("level", 1) < MIGRATION_UNLOCK_LEVEL:
            return
        self._migrations_announced.add(nxt)
        target = self._make_adapter(nxt)
        self.log(f"[SYSTEM] PROVISIONAL MIGRATION AVAILABLE -- realm "
                 f"{target.name} ({target.dialect}).", COLOR_ACCENT)
        self.log("[SYSTEM] Type MIGRATE to audit your spellbook.", COLOR_MUTED)

    def _audit(self, target_adapter):
        self.log(f"[MIGRATE] Auditing against {target_adapter.name} "
                 f"({target_adapter.dialect})...", COLOR_ACCENT)
        self.log(f"[MIGRATE] Target rules: "
                 f"{self._rules_summary(target_adapter)}", COLOR_MUTED)
        try:
            self.cursor.execute(
                "SELECT name, query, dialect_written FROM spellbook")
            spells = self.cursor.fetchall()
        except Exception:
            spells = []
        if not spells:
            self.log("  Spellbook empty. Nothing to audit.", COLOR_MUTED)
            return 0
        total_breaks = 0
        for name, query, dialect_written in spells:
            src_dialect = dialect_written or self.current_dialect
            self.log(f"  - {name}", COLOR_TEXT)
            diag = self._diagnose(query, src_dialect, target_adapter)
            if diag["breaks"]:
                total_breaks += len(diag["breaks"])
                for b in diag["breaks"]:
                    self.log(f"     [BREAKS] {b}", COLOR_DANGER)
            for w in diag["warnings"]:
                self.log(f"     [WARN]   {w}", COLOR_WARN)
            if diag["transpiled"] and diag["transpiled"].strip() != query.strip():
                self.log(f"     [TRANSPILE] {diag['transpiled']}",
                         COLOR_ACCENT)
            if not diag["breaks"] and not diag["warnings"]:
                self.log("     [OK]", COLOR_ACCENT)
        return total_breaks

    def _diagnose(self, query, src_dialect, target_adapter):
        result = {"breaks": [], "warnings": [], "transpiled": None}
        try:
            tree = sqlglot.parse_one(query, dialect=src_dialect)
        except Exception as exc:
            result["breaks"].append(f"cannot re-parse: {exc}")
            return result
        tgt_dialect = target_adapter.dialect
        for c in detect_constructs(tree):
            if target_adapter.tier not in CONSTRUCTS[c]["tiers"]:
                result["breaks"].append(
                    f"{c.upper()} has no binding in the target realm.")
        for rule_id, msg in check_strictness(
                tree, target_adapter.rules, SCHEMA_COLUMNS):
            result["breaks"].append(f"[{rule_id}] {msg}")
            hint = GRACEFUL_HINTS.get(rule_id)
            if hint:
                result["warnings"].append(f"hint: {hint}")
        for rule_id, msg in detect_dialect_hazards(
                query, src_dialect, tgt_dialect):
            result["warnings"].append(f"[{rule_id}] {msg}")
        try:
            result["transpiled"] = tree.sql(dialect=tgt_dialect)
        except Exception:
            pass
        return result

    def _report_migration_status(self):
        if self.mode != "all":
            self.log(f"[MIGRATE] Single-realm mode: {self.adapter.name}.",
                     COLOR_MUTED)
            self.log("[MIGRATE] Auditing spellbook against own rules...",
                     COLOR_ACCENT)
            self._audit(self.adapter)
            return
        nxt = self._next_realm()
        if nxt is None:
            self.log("[MIGRATE] You stand in the final realm.", COLOR_MUTED)
            self._audit(self.adapter)
            return
        target = self._make_adapter(nxt)
        self.log(f"[MIGRATE] Current: {self.adapter.name} "
                 f"({self.adapter.dialect})", COLOR_MUTED)
        self.log(f"[MIGRATE] Target : {target.name} "
                 f"({target.dialect})", COLOR_MUTED)
        breaks = self._audit(target)
        if breaks == 0:
            self.log("[MIGRATE] No breaks found.", COLOR_ACCENT)
            self.log("[MIGRATE] Type MIGRATE CONFIRM to cross.", COLOR_ACCENT)
        else:
            self.log(f"[MIGRATE] {breaks} break(s). Fix or re-bind before "
                     f"crossing.", COLOR_WARN)

    def _apply_migration(self):
        if self.mode != "all":
            self.log("[MIGRATE] Single-realm mode: crossings disabled.",
                     COLOR_MUTED)
            self.log("[MIGRATE] Launch without --realm to enable "
                     "progression.", COLOR_MUTED)
            return
        nxt = self._next_realm()
        if nxt is None:
            self.log("[MIGRATE] Final realm reached. Nothing to cross into.",
                     COLOR_MUTED)
            return
        target = self._make_adapter(nxt)
        self._cross_realm(target)
        self.log(f"[MIGRATE] Crossed into {target.name}.", COLOR_ACCENT)
        self.log(f"[MIGRATE] Strictness now enforced: "
                 f"{self._rules_summary(target)}", COLOR_MUTED)
        self.log("[MIGRATE] Spellbook text preserved. Fixes will re-bind in "
                 "the new realm.", COLOR_MUTED)

    def _cross_realm(self, target_adapter):
        try:
            self.cursor.execute(
                "SELECT id, handle, level, hp, max_hp, mana, max_mana, "
                "position_x, position_y, zone_tier FROM player_state")
            player_rows = self.cursor.fetchall()
        except Exception:
            player_rows = []
        try:
            self.cursor.execute(
                "SELECT name, query, mana_cost, hotbar_slot, times_cast, "
                "dialect_written, created_at FROM spellbook")
            spells = self.cursor.fetchall()
        except Exception:
            spells = []
        self.conn.close()
        self.adapter = target_adapter
        self.conn = self.adapter.connect(reinitialize=True)
        self.cursor = self.conn.cursor()
        self.adapter.init_schema(self.conn)
        try:
            self.cursor.execute("DELETE FROM player_state")
            self.cursor.execute("DELETE FROM spellbook")
            for row in player_rows:
                self.cursor.execute(
                    "INSERT INTO player_state (id, handle, level, hp, max_hp, "
                    "mana, max_mana, position_x, position_y, zone_tier) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", row)
            for s in spells:
                self.cursor.execute(
                    "INSERT INTO spellbook (name, query, mana_cost, "
                    "hotbar_slot, times_cast, dialect_written, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)", s)
            self.conn.commit()
        except Exception:
            pass
        self.world = self._world_init_or_load()
        self.adapter.post_connect(self.conn)
        self._migrations_announced = set()
        self._schema_damaged = set()
        self.refresh_state()
        self.refresh_hotbar()

    # ------------------------------------------------- mana
    def estimate_mana(self, tree):
        return max(1, int(sum(1 for _ in tree.walk()) * 0.75))

    # ---------------------------------------------- preview
    def _clear_preview(self):
        self._preview_mobs = set()
        self._preview_tiles = set()
        self._preview_count = 0
        self._preview_input = ""

    def _update_preview(self):
        """Called on every keystroke. Parse what's typed so far, and if
        it's a SELECT / UPDATE / DELETE, run a WHERE-only projection to
        find out which world rows would be touched."""
        self._preview_mobs = set()
        self._preview_tiles = set()
        self._preview_count = 0
        self._preview_input = self.current_input

        raw = self.current_input.strip().rstrip(";").strip()
        if not raw:
            return
        try:
            tree = sqlglot.parse_one(raw, dialect=self.current_dialect)
        except Exception:
            return
        if not isinstance(tree, (exp.Select, exp.Update, exp.Delete)):
            return

        target = getattr(tree, "this", None)
        table = getattr(target, "name", None) if target is not None else None
        if not table:
            return

        where = tree.args.get("where")
        where_sql = f" WHERE {where.sql()}" if where is not None else ""

        try:
            if table == "hostile_mobs":
                self.cursor.execute(
                    f"SELECT position_x, position_y FROM hostile_mobs"
                    f"{where_sql}")
                rows = self.cursor.fetchall()
                self._preview_mobs = {(r[0], r[1]) for r in rows}
                self._preview_count = len(self._preview_mobs)
            elif table == "map_tiles":
                self.cursor.execute(
                    f"SELECT x, y FROM map_tiles{where_sql}")
                rows = self.cursor.fetchall()
                self._preview_tiles = {(r[0], r[1]) for r in rows}
                self._preview_count = len(self._preview_tiles)
            elif table == "terminals":
                self.cursor.execute(
                    f"SELECT x, y FROM terminals{where_sql}")
                rows = self.cursor.fetchall()
                self._preview_tiles = {(r[0], r[1]) for r in rows}
                self._preview_count = len(self._preview_tiles)
        except Exception:
            # incomplete WHERE, bad column, dropped table -- silently
            # yield no preview. The player will learn from the error when
            # they hit Enter.
            self._preview_mobs = set()
            self._preview_tiles = set()
            self._preview_count = 0

    # ------------------------------------------------- fades
    def _push_fade(self, x, y, kind):
        self._fades.append(FadeEvent(x, y, kind, pygame.time.get_ticks()))

    def _tick_fades(self):
        now = pygame.time.get_ticks()
        self._fades = [f for f in self._fades
                       if now - f.started < f.duration]

    def _snapshot_mobs(self):
        try:
            self.cursor.execute(
                "SELECT position_x, position_y FROM hostile_mobs WHERE hp > 0")
            return {(r[0], r[1]) for r in self.cursor.fetchall()}
        except Exception:
            return set()

    def _snapshot_corrupted(self):
        try:
            self.cursor.execute(
                "SELECT x, y FROM map_tiles WHERE tile_type = 'corrupted'")
            return {(r[0], r[1]) for r in self.cursor.fetchall()}
        except Exception:
            return set()

    # --------------------------------------------- spell casting
    def execute_spell(self, raw_query, from_hotbar=False):
        query = raw_query.strip().rstrip(";").strip()
        if not query:
            return

        upper = query.upper()
        if upper == "MIGRATE":
            self._report_migration_status()
            return
        if upper == "MIGRATE CONFIRM":
            self._apply_migration()
            return
        if upper == "RECOVER":
            self._recovery_report()
            return
        if upper.startswith("RECOVER "):
            self._recovery_hint(query.split(None, 1)[1])
            return

        self.log(f"QUERY> {query}")

        try:
            parsed = [s for s in sqlglot.parse(query,
                                               dialect=self.current_dialect)
                      if s is not None]
        except ParseError as exc:
            self.log(f"  [PARSE FAILURE] The incantation dissolves: {exc}",
                     COLOR_WARN)
            return
        if not parsed:
            return
        if len(parsed) > 1:
            self.log("  [OVERLOAD] One incantation at a time.", COLOR_WARN)
            return

        tree = parsed[0]
        if not isinstance(tree, PERMITTED_KINDS):
            self.log("  [FORBIDDEN GLYPH] That is not a spell this deck can "
                     "channel.", COLOR_WARN)
            return

        if self.current_dialect == "mariadb" and "||" in query:
            self.log("  [DIALECT NOTE] '||' is logical OR here, not "
                     "concatenation. Use CONCAT(a, b) if you meant to join "
                     "strings.", COLOR_WARN)

        # Gate 1: pedagogy
        present = detect_constructs(tree)
        too_high = [c for c in present
                    if CONSTRUCTS[c]["level"] > self.player["level"]]
        if too_high:
            worst = max(too_high, key=lambda c: CONSTRUCTS[c]["level"])
            self.log(f"  [INSUFFICIENT CIRCUITRY] The {worst.upper()} pattern "
                     f"will not resolve. Requires level "
                     f"{CONSTRUCTS[worst]['level']}.", COLOR_WARN)
            self.log(f"    hint: {CONSTRUCTS[worst]['hint']}", COLOR_MUTED)
            return

        # Gate 2: realm tier
        unbound = [c for c in present
                   if self.adapter.tier not in CONSTRUCTS[c]["tiers"]]
        if unbound:
            worst = unbound[0]
            realms = "/".join(TIER_NAMES[t] for t in
                              sorted(CONSTRUCTS[worst]["tiers"]))
            self.log(f"  [REALM MISMATCH] {worst.upper()} has no binding in "
                     f"{self.adapter.name}. Only {realms} supports this "
                     f"glyph.", COLOR_WARN)
            self.log(f"    hint: {CONSTRUCTS[worst]['hint']}", COLOR_MUTED)
            return

        # Gate 3: strictness
        violations = check_strictness(tree, self.current_rules,
                                      SCHEMA_COLUMNS)
        if violations:
            rule_id, msg = violations[0]
            self.log(f"  [REALM REJECTED] {msg}", COLOR_WARN)
            hint = GRACEFUL_HINTS.get(rule_id)
            if hint:
                self.log(f"    hint: {hint}", COLOR_MUTED)
            return

        # Gate 4: mana
        cost = self.estimate_mana(tree)
        if cost > self.player["mana"]:
            self.log(f"  [MANA EXHAUSTED] {cost} required, "
                     f"{self.player['mana']} available. Move to recover.",
                     COLOR_WARN)
            return

        # --- snapshot world for post-query diffing
        is_ddl = isinstance(tree, (exp.Create, exp.Drop, exp.Alter))
        touches_tiles = (isinstance(tree, (exp.Update, exp.Delete)) and
                         getattr(getattr(tree, "this", None), "name", None)
                         == "map_tiles")
        before_mobs = self._snapshot_mobs()
        before_corr = self._snapshot_corrupted() if touches_tiles else set()

        self.adapter.begin_query()
        try:
            self.cursor.execute(query)
            if isinstance(tree, exp.Select):
                rows = self.cursor.fetchmany(self.MAX_ROWS)
                overflow = self.cursor.fetchone() is not None
                self._render_rows(rows, overflow)
            else:
                self.conn.commit()
                self.log(f"  -> [MUTATION APPLIED] {self.cursor.rowcount} "
                         f"row(s) affected.", COLOR_ACCENT)
        except Exception as exc:
            self.log(f"  {self.adapter.friendly_error(exc)}", COLOR_WARN)
            try:
                self.conn.rollback()
            except Exception:
                pass
            return

        # --- post-query world events
        if isinstance(tree, (exp.Update, exp.Delete, exp.Insert)):
            after_mobs = self._snapshot_mobs()
            for x, y in (before_mobs - after_mobs):
                self._push_fade(x, y, "mob")
            if touches_tiles:
                after_corr = self._snapshot_corrupted()
                for x, y in (before_corr - after_corr):
                    self._push_fade(x, y, "mend")

        # --- schema audit -- only for DDL
        if is_ddl:
            self._schema_audit()

        self._set_player(mana=self.player["mana"] - cost)
        self.refresh_state()
        self._clear_preview()

        if not from_hotbar:
            self.pending_bind = {"query": query, "mana_cost": cost}
            self.log("  [BIND?] Press 1-9 to engrave, or Esc to release.",
                     COLOR_ACCENT)

    def _render_rows(self, rows, overflow):
        if not rows:
            self.log("  -> [EMPTY SET: 0 rows]", COLOR_MUTED)
            return
        cols = [d[0] for d in (self.cursor.description or [])]
        widths = []
        for i, col in enumerate(cols):
            longest = max((len(str(r[i])) for r in rows), default=0)
            widths.append(min(max(len(col), longest), 18))
        if cols:
            self.log("  " + " | ".join(c.ljust(w) for c, w in
                                       zip(cols, widths)), COLOR_MUTED)
        for row in rows:
            self.log("  " + " | ".join(str(v)[:18].ljust(w)
                                       for v, w in zip(row, widths)),
                     COLOR_ACCENT)
        if overflow:
            self.log(f"  ... truncated at {self.MAX_ROWS} rows", COLOR_WARN)

    # ------------------------------------------- hotbar
    def cast_hotbar_slot(self, slot):
        try:
            self.cursor.execute(
                "SELECT name, query FROM spellbook WHERE hotbar_slot = ?",
                (slot,))
            row = self.cursor.fetchone()
        except Exception:
            row = None
        if not row:
            self.log(f"  [EMPTY SLOT] Hotbar {slot} holds no incantation.",
                     COLOR_MUTED)
            return
        name, query = row
        self.log(f"[HOTBAR {slot}] {name}", COLOR_MUTED)
        try:
            self.cursor.execute(
                "UPDATE spellbook SET times_cast = times_cast + 1 "
                "WHERE hotbar_slot = ?", (slot,))
            self.conn.commit()
        except Exception:
            pass
        self.execute_spell(query, from_hotbar=True)

    def bind_spell(self, slot):
        bind, self.pending_bind = self.pending_bind, None
        if not bind:
            return
        name = self._suggest_name(bind["query"])
        try:
            self.cursor.execute(
                "INSERT INTO spellbook (name, query, mana_cost, hotbar_slot, "
                "dialect_written) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(hotbar_slot) DO UPDATE SET "
                "name = excluded.name, query = excluded.query, "
                "mana_cost = excluded.mana_cost, "
                "dialect_written = excluded.dialect_written",
                (name, bind["query"], bind["mana_cost"], slot,
                 self.current_dialect),
            )
            self.conn.commit()
        except Exception as exc:
            self.log(f"  [BIND FAILED] {exc}", COLOR_WARN)
            return
        self.refresh_hotbar()
        self.log(f"  [ENGRAVED] Slot {slot} <- {name}", COLOR_ACCENT)
        self.log(f"    dialect_written = {self.current_dialect}", COLOR_MUTED)

    @staticmethod
    def _suggest_name(query):
        flat = " ".join(query.split())
        return flat[:22] + ("..." if len(flat) > 22 else "")

    # ------------------------------------------- movement
    def _screen_to_tile(self, sx, sy):
        if sx >= 700:
            return None
        tx = (sx + self.cam_x - GRID_ORIGIN_X) // GRID_SIZE
        ty = (sy + self.cam_y - GRID_ORIGIN_Y) // GRID_SIZE
        if 0 <= tx < self.world.width and 0 <= ty < self.world.height:
            return (tx, ty)
        return None

    def _set_mouse_target(self, pos, immediate=False):
        tile = self._screen_to_tile(*pos)
        if tile is None:
            return
        self._move_target = tile
        if immediate:
            self._next_step_ms = 0

    def _next_step_toward(self, goal):
        start = (self.player["position_x"], self.player["position_y"])
        if start == goal:
            return None
        if self.world.tile_at(*goal) != map_gen.FLOOR:
            if (abs(goal[0] - start[0]) + abs(goal[1] - start[1]) == 1
                    and self.world.tile_at(*goal) == map_gen.CORRUPTED):
                return (goal[0] - start[0], goal[1] - start[1])
            return None
        queue = deque([start])
        came_from = {start: None}
        while queue:
            cx, cy = queue.popleft()
            if (cx, cy) == goal:
                break
            for dx, dy in ((0, -1), (0, 1), (-1, 0), (1, 0)):
                nx, ny = cx + dx, cy + dy
                if ((nx, ny) not in came_from and
                        self.world.tile_at(nx, ny) == map_gen.FLOOR):
                    came_from[(nx, ny)] = (cx, cy)
                    queue.append((nx, ny))
        if goal not in came_from:
            return None
        cur = goal
        while came_from[cur] != start:
            cur = came_from[cur]
        return (cur[0] - start[0], cur[1] - start[1])

    def _update_mouse_movement(self):
        if self._mouse_held:
            self._set_mouse_target(pygame.mouse.get_pos())
        if not self._move_target:
            return
        now = pygame.time.get_ticks()
        if now < self._next_step_ms:
            return
        step = self._next_step_toward(self._move_target)
        if step is None:
            self._move_target = None
            return
        self.try_move(*step)
        self._next_step_ms = now + self.MOVE_STEP_MS
        if (self.player["position_x"],
                self.player["position_y"]) == self._move_target:
            self._move_target = None

    def try_move(self, dx, dy):
        nx = self.player["position_x"] + dx
        ny = self.player["position_y"] + dy
        tile = self.world.tile_at(nx, ny)
        if tile != map_gen.FLOOR:
            if tile == map_gen.CORRUPTED:
                self.log("[VOID] The Nothingness is unyielding here. Mend "
                         "the schema to restore passage.", COLOR_WARN)
            return
        room = self.world.room_at(nx, ny)
        zone = room.tier if room else self.player["zone_tier"]
        # Portable clamp. MIN(LEAST) is dialect-specific; do it in Python.
        new_mana = min(self.player["max_mana"],
                       self.player["mana"] + MANA_PER_STEP)
        try:
            self.cursor.execute(
                "UPDATE player_state SET position_x = ?, position_y = ?, "
                "mana = ?, zone_tier = ? WHERE id = 1",
                (nx, ny, new_mana, zone),
            )
            self.conn.commit()
        except Exception as exc:
            self._note_schema_error("player_state", exc)
            return
        if room and zone != self.player["zone_tier"]:
            self.log(f"[ZONE] Entered tier {zone} sector.", COLOR_ACCENT)
        self.refresh_state()

    # ------------------------------------------- loot
    def roll_loot_drop(self, zone_tier=1):
        table = [
            {"item": "Scrap CRT Deck Mk.I", "rarity": "Common",
             "slot": "HUD", "tier": 1, "weight": 50},
            {"item": "Frayed Copper Interface", "rarity": "Common",
             "slot": "CABLE", "tier": 1, "weight": 35},
            {"item": "Overclocked Heat Sink", "rarity": "Uncommon",
             "slot": "MOD", "tier": 2, "weight": 12},
            {"item": "Shielded Subnet Cable", "rarity": "Uncommon",
             "slot": "CABLE", "tier": 2, "weight": 8},
            {"item": "Subquery Processing Core", "rarity": "Rare",
             "slot": "HUD", "tier": 3, "weight": 3},
            {"item": "Black Hat Root Console", "rarity": "Epic",
             "slot": "DECK", "tier": 3, "weight": 1},
        ]
        pool = [i for i in table if i["tier"] <= zone_tier]
        total = sum(i["weight"] for i in pool)
        if not total:
            return None
        roll, cumulative = random.randint(1, total), 0
        for entry in pool:
            cumulative += entry["weight"]
            if roll <= cumulative:
                try:
                    self.cursor.execute(
                        "INSERT INTO inventory (item_name, rarity, "
                        "slot_type) VALUES (?, ?, ?)",
                        (entry["item"], entry["rarity"], entry["slot"]),
                    )
                    self.conn.commit()
                except Exception as exc:
                    self._note_schema_error("inventory", exc)
                    return None
                self.log(f"[LOOT] ({entry['rarity']}) {entry['item']}",
                         COLOR_ACCENT)
                return entry
        return None

    # ------------------------------------------- assets
    def load_assets(self):
        self.player_img = None
        self.mob_img = None
        try:
            if os.path.exists("assets/chibi_char.png"):
                img = pygame.image.load("assets/chibi_char.png") \
                          .convert_alpha()
                self.player_img = pygame.transform.scale(img, (32, 32))
            if os.path.exists("assets/chibi_mob.png"):
                img = pygame.image.load("assets/chibi_mob.png") \
                          .convert_alpha()
                self.mob_img = pygame.transform.scale(img, (28, 28))
        except pygame.error as exc:
            print(f"[WARNING] Asset load failed: {exc}")

    # ------------------------------------------- events
    NUMBER_KEYS = {
        pygame.K_1: 1, pygame.K_2: 2, pygame.K_3: 3, pygame.K_4: 4,
        pygame.K_5: 5, pygame.K_6: 6, pygame.K_7: 7, pygame.K_8: 8,
        pygame.K_9: 9,
        pygame.K_KP1: 1, pygame.K_KP2: 2, pygame.K_KP3: 3, pygame.K_KP4: 4,
        pygame.K_KP5: 5, pygame.K_KP6: 6, pygame.K_KP7: 7,
        pygame.K_KP8: 8, pygame.K_KP9: 9,
    }

    def handle_events(self):
        for event in pygame.event.get():
            if event.type == pygame.QUIT:
                return False
            if event.type == pygame.MOUSEBUTTONDOWN and event.button == 1:
                self._mouse_held = True
                self._set_mouse_target(event.pos, immediate=True)
                continue
            if event.type == pygame.MOUSEBUTTONUP and event.button == 1:
                self._mouse_held = False
                continue
            if event.type == pygame.MOUSEMOTION and self._mouse_held:
                self._set_mouse_target(event.pos)
                continue
            if event.type != pygame.KEYDOWN:
                continue

            if self.pending_bind:
                if event.key == pygame.K_ESCAPE:
                    self.pending_bind = None
                    self.log("  [BIND CANCELLED] The glyph disperses.",
                             COLOR_MUTED)
                    continue
                if event.key in self.NUMBER_KEYS:
                    self.bind_spell(self.NUMBER_KEYS[event.key])
                    continue
                self.pending_bind = None

            if event.key in (pygame.K_UP, pygame.K_DOWN,
                             pygame.K_LEFT, pygame.K_RIGHT):
                self._move_target = None
            if event.key == pygame.K_UP:
                self.try_move(0, -1)
                continue
            if event.key == pygame.K_DOWN:
                self.try_move(0, 1)
                continue
            if event.key == pygame.K_LEFT:
                self.try_move(-1, 0)
                continue
            if event.key == pygame.K_RIGHT:
                self.try_move(1, 0)
                continue

            if event.key in self.NUMBER_KEYS and not self.current_input:
                self.cast_hotbar_slot(self.NUMBER_KEYS[event.key])
                continue

            if event.key == pygame.K_F2:
                self._set_player(level=self.player["level"] + 1)
                self.refresh_state()
                self.log(f"[DEV] Level -> {self.player['level']}", COLOR_WARN)
                continue
            if event.key == pygame.K_F3:
                self._set_player(mana=self.player["max_mana"])
                self.refresh_state()
                self.log("[DEV] Mana restored.", COLOR_WARN)
                continue

            if event.key == pygame.K_RETURN:
                if self.current_input.strip():
                    query, self.current_input = self.current_input, ""
                    self.execute_spell(query)
            elif event.key == pygame.K_BACKSPACE:
                self.current_input = self.current_input[:-1]
                self._update_preview()
            elif event.key == pygame.K_ESCAPE:
                self.current_input = ""
                self._clear_preview()
            elif event.unicode.isprintable() and event.unicode:
                self.current_input += event.unicode
                self._update_preview()
        return True

    # ------------------------------------------- camera & drawing
    def _compute_camera(self):
        TILE = GRID_SIZE
        view_w, view_h = 700, 720
        px = self.player["position_x"] * TILE + TILE // 2
        py = self.player["position_y"] * TILE + TILE // 2
        self.cam_x = max(0, min(px - view_w // 2,
                                self.world.width * TILE - view_w))
        self.cam_y = max(0, min(py - view_h // 2,
                                self.world.height * TILE - view_h))

    def _tile_to_screen(self, tx, ty):
        return (tx * GRID_SIZE - self.cam_x + GRID_ORIGIN_X,
                ty * GRID_SIZE - self.cam_y + GRID_ORIGIN_Y)

    def _visible_tile_range(self):
        TILE = GRID_SIZE
        x0 = max(0, self.cam_x // TILE - 1)
        y0 = max(0, self.cam_y // TILE - 1)
        x1 = min(self.world.width, x0 + (700 // TILE) + 3)
        y1 = min(self.world.height, y0 + (720 // TILE) + 3)
        return x0, y0, x1, y1

    # ------------------------------------------- floor & tile drawing
    def _draw_floor_tile(self, sx, sy, TILE, tx, ty):
        """Base floor + per-template decoration."""
        room = self.world.room_at(tx, ty)
        pygame.draw.rect(self.screen, (22, 26, 34), (sx, sy, TILE, TILE))
        pygame.draw.rect(self.screen, (30, 36, 48), (sx, sy, TILE, TILE), 1)
        if room is None:
            return
        rng = random.Random(tx * 173 + ty * 37)
        tmpl = room.template
        if tmpl == "server_farm":
            for cy in (sy + 4, sy + TILE // 2 + 2):
                for cx in (sx + 3, sx + TILE // 2 + 1):
                    if rng.random() < 0.75:
                        pygame.draw.rect(
                            self.screen, (14, 18, 26),
                            (cx, cy, 5, TILE // 2 - 4))
        elif tmpl == "slum_alley":
            for _ in range(rng.randint(1, 3)):
                ex = sx + rng.randint(3, TILE - 5)
                ey = sy + rng.randint(3, TILE - 5)
                pygame.draw.ellipse(self.screen, (18, 20, 26),
                                    (ex, ey, 3, 2))
        elif tmpl == "archive_vault":
            pygame.draw.line(self.screen, (36, 44, 56),
                             (sx + 4, sy + TILE // 2),
                             (sx + TILE - 4, sy + TILE // 2), 1)
            pygame.draw.line(self.screen, (36, 44, 56),
                             (sx + TILE // 2, sy + 4),
                             (sx + TILE // 2, sy + TILE - 4), 1)
        elif tmpl == "broken_plaza":
            for _ in range(rng.randint(1, 2)):
                cx = sx + rng.randint(4, TILE - 8)
                cy = sy + rng.randint(4, TILE - 8)
                pygame.draw.rect(self.screen, (32, 30, 26),
                                 (cx, cy, rng.randint(4, 8),
                                  rng.randint(2, 4)))
        elif tmpl in ("data_exchange", "corporate_lobby"):
            pygame.draw.rect(self.screen, (28, 32, 44),
                             (sx + 3, sy + 3, TILE - 6, TILE - 6), 1)
        # subtle global grime
        if rng.random() < 0.15:
            gx = sx + rng.randint(2, TILE - 3)
            gy = sy + rng.randint(2, TILE - 3)
            pygame.draw.rect(self.screen, (14, 16, 22), (gx, gy, 1, 1))

    def _draw_corrupted_tile(self, sx, sy, TILE, tx, ty):
        """Dark substrate. Per-tile phase-offset traces. No bright border.
        The absence is fewer pixels, not more."""
        pygame.draw.rect(self.screen, (8, 10, 14), (sx, sy, TILE, TILE))
        lx, ly, lx2, ly2 = self._corrupted_traces(tx, ty, TILE)
        now = pygame.time.get_ticks()
        phase = (tx * 37 + ty * 53) % 1800
        pulse = int(18 + 16 * (1 - abs(((now + phase) % 1800) - 900) / 900))
        trace_color = (pulse, min(255, pulse + 10), max(0, pulse - 2))
        for i, (x1, y1, x2, y2) in enumerate((lx, ly, lx2, ly2)):
            pass  # placeholder, replaced below
        for (x1, y1, x2, y2) in (lx, ly, lx2, ly2):
            pygame.draw.line(self.screen, trace_color,
                             (sx + x1, sy + y1),
                             (sx + x2, sy + y2), 1)

    def _corrupted_traces(self, tx, ty, TILE):
        key = (tx, ty, TILE)
        if key in self._trace_cache:
            return self._trace_cache[key]
        rng = random.Random(tx * 73 + ty * 131)
        traces = []
        for _ in range(4):
            x1 = rng.randint(2, TILE - 2)
            y1 = rng.randint(2, TILE - 2)
            x2 = max(1, min(TILE - 2, x1 + rng.randint(-8, 8)))
            y2 = max(1, min(TILE - 2, y1 + rng.choice([-6, -3, 3, 6])))
            traces.append((x1, y1, x2, y2))
        self._trace_cache[key] = traces
        return traces

    def _glow_surface(self, radius, rgba):
        key = (radius, rgba)
        if key in self._glow_cache:
            return self._glow_cache[key]
        surf = pygame.Surface((radius * 2, radius * 2), pygame.SRCALPHA)
        for r in range(radius, 0, -3):
            alpha = int(rgba[3] * (1 - r / radius) ** 2)
            if alpha <= 0:
                continue
            pygame.draw.circle(surf, (*rgba[:3], alpha),
                               (radius, radius), r)
        self._glow_cache[key] = surf
        return surf

    def draw_world(self):
        self._compute_camera()
        TILE = GRID_SIZE
        x0, y0, x1, y1 = self._visible_tile_range()

        # 1. floors (with per-template decorative variants) + corrupted
        for ty in range(y0, y1):
            for tx in range(x0, x1):
                tile = self.world.tile_at(tx, ty)
                sx, sy = self._tile_to_screen(tx, ty)
                if tile == map_gen.FLOOR:
                    self._draw_floor_tile(sx, sy, TILE, tx, ty)
                elif tile == map_gen.CORRUPTED:
                    self._draw_corrupted_tile(sx, sy, TILE, tx, ty)

        # 2. preview highlights -- on the floor plane, before Y-sort
        for (tx, ty) in self._preview_tiles:
            if x0 <= tx < x1 and y0 <= ty < y1:
                sx, sy = self._tile_to_screen(tx, ty)
                pygame.draw.rect(self.screen, (255, 235, 80),
                                 (sx + 2, sy + 2, TILE - 4, TILE - 4), 2)

        # 3. move-target marker
        if self._move_target:
            tx, ty = self._move_target
            if x0 <= tx < x1 and y0 <= ty < y1:
                sx, sy = self._tile_to_screen(tx, ty)
                pygame.draw.rect(self.screen, COLOR_ACCENT,
                                 (sx + 4, sy + 4, TILE - 8, TILE - 8), 1)

        # 4. terminal glow pass -- additive light on floors before Y-sort
        glow = self._glow_surface(int(TILE * 1.8), (0, 255, 200, 40))
        for t in self.world.terminals:
            if x0 - 2 <= t.x < x1 + 2 and y0 - 2 <= t.y < y1 + 2:
                sx, sy = self._tile_to_screen(t.x, t.y)
                gr = glow.get_width() // 2
                cx = sx + TILE // 2 - gr
                cy = sy + TILE // 2 - gr
                self.screen.blit(glow, (cx, cy),
                                 special_flags=pygame.BLEND_ADD)

        # 5. Y-sort queue
        queue = []
        for ty in range(y0, y1):
            for tx in range(x0, x1):
                if self.world.tile_at(tx, ty) == map_gen.WALL:
                    queue.append(((ty + 1) * TILE, "wall", tx, ty))

        for t in self.world.terminals:
            if x0 <= t.x < x1 and y0 <= t.y < y1:
                queue.append(((t.y + 1) * TILE, "terminal", t.x, t.y, t))

        for mx, my, _hp in self.mobs:
            if x0 <= mx < x1 and y0 <= my < y1:
                queue.append(((my + 1) * TILE, "mob", mx, my))

        for ev in self._fades:
            if x0 <= ev.x < x1 and y0 <= ev.y < y1:
                queue.append(((ev.y + 1) * TILE + 1, "fade", ev.x, ev.y, ev))

        queue.append(((self.player["position_y"] + 1) * TILE, "player",
                      None, None))
        queue.sort(key=lambda e: e[0])

        for entry in queue:
            kind = entry[1]
            if kind == "wall":
                _y, _k, tx, ty = entry
                sx, sy = self._tile_to_screen(tx, ty)
                wh = WALL_HEIGHT_FACE(sx, sy)
                pygame.draw.rect(self.screen, (40, 46, 58),
                                 (sx, sy - wh, TILE, wh + TILE))
                pygame.draw.rect(self.screen, (68, 78, 96),
                                 (sx, sy - wh, TILE, wh))
                pygame.draw.line(self.screen, (110, 130, 160),
                                 (sx, sy - wh), (sx + TILE, sy - wh), 1)
            elif kind == "terminal":
                _y, _k, tx, ty, _t = entry
                sx, sy = self._tile_to_screen(tx, ty)
                pulse = int(180 + 60 * abs((pygame.time.get_ticks() % 700)
                                           - 350) / 350)
                pygame.draw.rect(self.screen,
                                 (0, pulse, min(255, pulse + 40)),
                                 (sx + 10, sy + TILE - 30, TILE - 20, 24))
                pygame.draw.rect(self.screen, (0, 255, 200),
                                 (sx + 10, sy + TILE - 30, TILE - 20, 24), 1)
            elif kind == "mob":
                _y, _k, mx, my = entry
                sx, sy = self._tile_to_screen(mx, my)
                is_preview = (mx, my) in self._preview_mobs
                if self.mob_img:
                    self.screen.blit(
                        self.mob_img,
                        (sx + 6, sy + TILE - self.mob_img.get_height() - 4))
                else:
                    pygame.draw.rect(
                        self.screen, COLOR_DANGER,
                        (sx + 8, sy + TILE - 28, TILE - 16, TILE - 16))
                if is_preview:
                    pygame.draw.rect(
                        self.screen, (255, 235, 80),
                        (sx + 4, sy + TILE - 30, TILE - 8, TILE - 8), 2)
            elif kind == "fade":
                _y, _k, fx, fy, ev = entry
                self._draw_fade(ev, TILE)
            elif kind == "player":
                px = self.player["position_x"]
                py = self.player["position_y"]
                sx, sy = self._tile_to_screen(px, py)
                if self.player_img:
                    self.screen.blit(
                        self.player_img,
                        (sx + 4, sy + TILE - self.player_img.get_height() - 4))
                else:
                    pygame.draw.rect(self.screen, COLOR_ACCENT,
                                     (sx + 4, sy + TILE - 32,
                                      TILE - 12, TILE - 12))

    def _draw_fade(self, ev, TILE):
        elapsed = pygame.time.get_ticks() - ev.started
        if elapsed >= ev.duration:
            return
        alpha = int(255 * (1 - elapsed / ev.duration))
        sx, sy = self._tile_to_screen(ev.x, ev.y)
        if ev.kind == "mob":
            if self.mob_img:
                ghost = self.mob_img.copy()
                ghost.set_alpha(alpha)
                self.screen.blit(
                    ghost,
                    (sx + 6, sy + TILE - self.mob_img.get_height() - 4))
            else:
                surf = pygame.Surface((TILE - 16, TILE - 16),
                                      pygame.SRCALPHA)
                surf.fill((*COLOR_DANGER, alpha))
                self.screen.blit(surf, (sx + 8, sy + TILE - 28))
        elif ev.kind == "mend":
            r = int((1 - elapsed / ev.duration) * (TILE // 2))
            surf = pygame.Surface((TILE, TILE), pygame.SRCALPHA)
            pygame.draw.circle(surf, (120, 255, 200, alpha),
                               (TILE // 2, TILE // 2), max(2, r))
            self.screen.blit(surf, (sx, sy),
                             special_flags=pygame.BLEND_ADD)

    # ------------------------------------------- HUD
    @staticmethod
    def wrap(text, width=62):
        lines = []
        for raw in text.split("\n"):
            line = ""
            for word in raw.split(" "):
                if not line:
                    line = word
                elif len(line) + 1 + len(word) <= width:
                    line += " " + word
                else:
                    lines.append(line)
                    line = word
            lines.append(line)
        return lines

    def draw_hud(self):
        panel = pygame.Rect(700, 20, 560, 680)
        pygame.draw.rect(self.screen, COLOR_PANEL, panel)
        pygame.draw.rect(self.screen, COLOR_MUTED, panel, 2)

        self.screen.blit(self.font_large.render(
            "=== QUERY SPELL WORKBENCH ===", True, COLOR_TEXT), (720, 36))

        p = self.player
        status = (f"LVL {p['level']}  HP {p['hp']}/{p['max_hp']}  "
                  f"MANA {p['mana']}/{p['max_mana']}  "
                  f"POS {p['position_x']},{p['position_y']}  "
                  f"REALM {self.adapter.name}")
        self.screen.blit(self.font_small.render(status, True, COLOR_ACCENT),
                         (720, 62))

        if self._schema_damaged:
            missing = sorted(t for t in self._schema_damaged
                             if not t.startswith("__err_"))
            if missing:
                banner = f"!! SCHEMA DAMAGE: {', '.join(missing)} !!"
                self.screen.blit(
                    self.font_small.render(banner, True, COLOR_DANGER),
                    (720, 78))

        top, bottom, line_h = 96, 556, 17
        max_lines = (bottom - top) // line_h
        rendered = []
        for text, color in self.console:
            for chunk in self.wrap(text):
                rendered.append((chunk, color))
        for i, (chunk, color) in enumerate(rendered[-max_lines:]):
            self.screen.blit(self.font_small.render(chunk, True, color),
                             (720, top + i * line_h))

        for slot in range(1, 10):
            box = pygame.Rect(720 + (slot - 1) * 56, 566, 52, 26)
            occupied = slot in self.hotbar
            pygame.draw.rect(self.screen, COLOR_BG, box)
            pygame.draw.rect(self.screen,
                             COLOR_ACCENT if occupied else COLOR_MUTED,
                             box, 1)
            self.screen.blit(self.font_small.render(
                str(slot), True, COLOR_ACCENT if occupied else COLOR_MUTED),
                (box.x + 6, box.y + 5))

        box = pygame.Rect(720, 618, 520, 38)
        pygame.draw.rect(self.screen, COLOR_BG, box)
        pygame.draw.rect(self.screen, COLOR_TEXT, box, 1)

        prompt, shown = "QUERY> ", self.current_input
        if len(prompt) + len(shown) > 58:
            shown = "..." + self.current_input[-(58 - len(prompt) - 1):]
        self.screen.blit(self.font_small.render(f"{prompt}{shown}_", True,
                                                COLOR_TEXT), (733, 629))

        # preview count -- the "yes, this is doing something" feedback
        if self._preview_count > 0:
            hint_txt = f"-> {self._preview_count} row(s) match"
            self.screen.blit(
                self.font_small.render(hint_txt, True, (255, 235, 80)),
                (1010, 629))
        elif self.current_input.strip():
            self.screen.blit(
                self.font_small.render("-> 0 rows match", True, COLOR_MUTED),
                (1010, 629))

        hint = ("F2 lvl  F3 mana  MIGRATE audit  RECOVER schema"
                + ("  MIGRATE CONFIRM cross" if self.mode == "all"
                   else "  (single-realm mode)"))
        self.screen.blit(self.font_small.render(hint, True, COLOR_MUTED),
                         (720, 666))

    def run(self):
        running = True
        while running:
            running = self.handle_events()
            self._update_mouse_movement()
            self._tick_fades()
            self.screen.fill(COLOR_BG)
            self.draw_world()
            self.draw_hud()
            pygame.display.flip()
            self.clock.tick(FPS)
        self.conn.close()
        pygame.quit()
        sys.exit()


# ------------------------------------------------------- CLI
def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="query",
        description="QUERY: The Query That Saved The World (v0.7)",
        epilog=("Run with no arguments for DEV mode (SQLite, permissive). "
                "Use --realm to lock into one engine; use --all to progress "
                "through DEV -> STAGING -> PROD."),
    )
    parser.add_argument("--realm", choices=["dev", "staging", "prod"],
                        help="Lock into one realm only. No migration upward.")
    parser.add_argument("--all", action="store_true",
                        help="Full progression: start DEV, migrate up to PROD.")
    parser.add_argument("--fresh", action="store_true",
                        help="Wipe all save files before starting.")
    args = parser.parse_args(argv)

    if args.all and args.realm:
        parser.error("--all and --realm are mutually exclusive.")

    if args.fresh:
        for f in ("query_sqlite.db", "query_maria.db", "query_postgres.db"):
            if os.path.exists(f):
                try:
                    os.remove(f)
                except OSError as exc:
                    print(f"[WARN] Could not remove {f}: {exc}")

    if args.all:
        start_tier, mode = 1, "all"
    elif args.realm:
        start_tier = {"dev": 1, "staging": 2, "prod": 3}[args.realm]
        mode = "single"
    else:
        start_tier, mode = 1, "single"

    if start_tier == 1:
        from sqlite_db import SQLiteAdapter
        adapter = SQLiteAdapter("query_sqlite.db")
    elif start_tier == 2:
        from maria_db import MariaDBAdapter
        adapter = MariaDBAdapter("query_maria.db")
    else:
        from postgres_db import PostgresAdapter
        adapter = PostgresAdapter("query_postgres.db")

    QueryGameEngine(adapter=adapter, mode=mode).run()


if __name__ == "__main__":
    main()


// --- NEXT BLOCK ---

[SCHEMA LOSS] hostile_mobs has been unmade.
    columns needed: id, name, hp, armor_class, ...
    type RECOVER hostile_mobs for a starting DDL pattern.
