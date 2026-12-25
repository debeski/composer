"""How Redis keeps its data: the persistence and damaged append-only file checks, and moving a damaged file aside."""

from typing import Any, Dict, Optional

from .. import redis_persistence
from .findings import _result, FAIL, OK, WARN


class RedisDataMixin:
    # --- Redis persistence -------------------------------------------------------

    def _redis_definition(self) -> Optional[Dict[str, Any]]:
        if redis_persistence.SERVICE not in set(self.services):
            return None
        config = self.compose_config_json() or {}
        services = config.get("services") if isinstance(config.get("services"), dict) else {}
        definition = services.get(redis_persistence.SERVICE)
        return definition if isinstance(definition, dict) else None

    def _check_redis_persistence(self) -> Optional[Dict[str, Any]]:
        """Does Redis keep RDB snapshots, which a hard stop cannot leave half-written?"""
        definition = self._redis_definition()
        if definition is None:
            return None
        name = "redis-persistence"
        state = redis_persistence.classify(definition.get("command"))
        if state == redis_persistence.AOF:
            return _result(
                WARN, name,
                "Redis keeps its data in an append-only file (--appendonly yes). A hard power-off or a killed Docker "
                "can leave that file half-written, and Redis then refuses to start: it restarts in a loop and the "
                "app loses its cache and sessions until someone repairs the file.",
                fix="Run './start.sh check --fix': it switches Redis to RDB snapshots (--appendonly no --save 60 1, "
                "its other flags kept), archives the Compose file and recreates redis. A snapshot is renamed into "
                "place only when complete; after a crash up to about a minute of cache and sessions is lost, so a "
                "few users sign in again. At a terminal it asks first: answer no to keep the append-only file.",
                manual="edit redis's command in the Compose file by hand: replace --appendonly yes with "
                "--appendonly no --save 60 1 --stop-writes-on-bgsave-error no and keep its other flags, then run './start.sh'",
            )
        if redis_persistence.stops_writing(definition.get("command")):
            return _result(
                WARN, name,
                "When Redis cannot write a snapshot, on a full disk for example, it refuses every write: the app loses its "
                "cache and nobody can sign in until there is space again.",
                fix="Run './start.sh check --fix': it adds --stop-writes-on-bgsave-error no to redis's command and "
                "recreates redis, so Redis goes on from memory.",
                manual="add --stop-writes-on-bgsave-error no to redis's command in the Compose file, then run './start.sh'",
            )
        if state == redis_persistence.CUSTOM:
            return _result(
                OK, name,
                "Redis runs its own configuration file or command; Composer leaves its persistence alone.",
            )
        return _result(
            OK, name,
            "Redis keeps RDB snapshots, not an append-only file: a hard stop leaves the last complete snapshot.",
        )

    def _check_redis_aof(self, report_ok: bool = False) -> Optional[Dict[str, Any]]:
        """Is redis crash-looping on an append-only file it cannot read?"""
        name = "redis-aof-corrupt"
        service = redis_persistence.SERVICE
        if service not in set(self.services):
            return None
        rows = [row for row in self._container_states() if row["service"] == service]
        down = [row for row in rows if self._crash_looping(row) or row["state"] in ("exited", "dead")]
        quiet = _result(OK, name, "Redis is not restarting on a damaged append-only file.") if report_ok else None
        if not down:
            return quiet
        ok, out, err = self.run_docker_compose(["logs", "--no-color", "--tail", "60", service], timeout=20)
        text = f"{out or ''}\n{err or ''}"
        match = redis_persistence.AOF_ERROR.search(text)
        if not match:
            return quiet
        line = next((line for line in text.splitlines() if redis_persistence.AOF_ERROR.search(line)), match.group(0))
        return _result(
            FAIL, name,
            "Redis cannot start: its append-only file is damaged, most likely by a hard stop while it was "
            f"writing, so it restarts in a loop and the app cannot reach its cache or sessions. Redis says: "
            f"{line.split('|', 1)[-1].strip()[:240]}",
            fix="Run './start.sh check --fix': it stops redis, moves the append-only files aside into aof-archive/ "
            "on the same volume (kept, not deleted) with a one-off container that has no network, switches Redis "
            "to RDB snapshots and recreates it. Redis starts from its last snapshot, or empty, so users sign in "
            "once more.",
        )

    def _recover_redis_aof(self) -> Dict[str, Any]:
        """Stop redis and move its append-only files aside on its own volume; redis is then recreated."""
        from datetime import datetime, timezone

        name = "fix:redis-aof-corrupt"
        service = redis_persistence.SERVICE
        forced = getattr(self, "_fix_force_recreate", None)
        if forced is None:
            forced = self._fix_force_recreate = set()
        # Switching to snapshots alone ends the loop, since Redis then ignores the
        # damaged files: redis is recreated even if they cannot be moved aside.
        forced.add(service)
        with self._deployment_environment():
            model = self.compose_config_json() or {}
            services = model.get("services") if isinstance(model.get("services"), dict) else {}
            redis = services.get(service) if isinstance(services.get(service), dict) else {}
            self.run_docker_compose(["stop", service], timeout=60)
            volume, target = redis_persistence.data_volume(model, redis.get("command"))
            image = str(redis.get("image") or "")
            if not volume or not image:
                return _result(
                    WARN, name,
                    "redis keeps no named volume at its data directory, so there are no append-only files to move "
                    "aside; it is recreated on snapshots.",
                )
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            try:
                argv = redis_persistence.move_aside_argv(volume, image, stamp, target, redis.get("command"))
            except redis_persistence.RedisPersistenceError as exc:
                return self._redis_still_down(name, str(exc), volume, image, target, redis.get("command"), stamp)
            ok, out, err = self.run_command(argv, timeout=120)
        archive = f"{redis_persistence.ARCHIVE_DIR}/{stamp}/"
        if not ok:
            detail = (str(err or out or "").strip().splitlines() or ["no reason given"])[-1][:300]
            return self._redis_still_down(
                name, f"Could not move the append-only files on {volume} aside ({detail}).",
                volume, image, target, redis.get("command"), stamp,
            )
        moved = redis_persistence.moved_names(out)
        if not moved:
            return _result(
                OK, name,
                f"No append-only file was left on {volume}; redis is recreated on snapshots.",
            )
        return _result(
            OK, name,
            f"Moved {', '.join(moved)} aside into {archive} on the {volume} volume (kept, not deleted). Redis "
            "starts from its last snapshot, or empty, so users sign in once more.",
        )

    @staticmethod
    def _redis_still_down(name, why, volume, image, target, command, stamp) -> Dict[str, Any]:
        """The append-only files stay where Redis reads them: say Redis stays down, and how to move them."""
        tokens = command if isinstance(command, list) else str(command or "").split()
        tokens = [str(token) for token in tokens]
        directory = "appendonlydir"
        for index, token in enumerate(tokens):
            if token == "--appenddirname" and index + 1 < len(tokens):
                directory = tokens[index + 1]
        data = target or "/data"
        archive = f"{data}/{redis_persistence.ARCHIVE_DIR}/{stamp}"
        move = (
            f"docker run --rm --network none -v {volume}:{data} --entrypoint sh {image} -c "
            f"'mkdir -p {archive} && mv \"{data}/{directory}\" {archive}/'"
        )
        entry = _result(
            FAIL, name,
            f"{why} Redis 7 reads the append-only manifest at start even with --appendonly no, so switching to "
            f"snapshots does not end the loop: redis stays down until the files are moved aside. With redis "
            f"stopped, run: {move}; then run './start.sh'.",
        )
        entry["manual"] = f"move the append-only directory aside by hand ({move}), then ./start.sh"
        return entry
