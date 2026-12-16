from json_test_case import JsonTestCase
from valkeytests.conftest import resource_port_tracker
from valkeytests.util.waiters import wait_for_equal, wait_for_true
from valkey import ResponseError
import json
import os
import pytest

ALL_SLOTS = (0, 16383)
NUM_DOCUMENTS = 64
LARGE_ARRAY_LENGTH = 50000


def _text(value):
    return value.decode() if isinstance(value, bytes) else value


class TestAtomicSlotMigration(JsonTestCase):
    """
    Atomic slot migration (CLUSTER MIGRATESLOTS, Valkey 9.0 and later) is refused by the server
    unless every loaded module has declared VALKEYMODULE_OPTIONS_HANDLE_ATOMIC_SLOT_MIGRATION.
    These tests move every slot of a two node cluster and check that the documents, and the
    module's count of them that is kept outside of the keyspace, follow the slots.
    """

    def teardown(self):
        # The base class only flushes the default server. ASAN reports documents still live at exit.
        try:
            for server in self.server_list:
                server.client.execute_command("FLUSHALL SYNC")
        finally:
            super(TestAtomicSlotMigration, self).teardown()

    def start_cluster(self, target_args=None):
        """Starts two cluster enabled servers, the first one owning every slot, and returns their clients."""
        if os.environ.get("VALKEY_EXTERNAL_SERVER", "false").lower() == "true":
            pytest.skip("Needs two cluster enabled servers that the test starts itself")
        version = self.client.info("server").get("valkey_version", "0.0.0")
        if tuple(int(part) for part in version.split(".")[:2]) < (9, 0):
            pytest.skip(f"Atomic slot migration is not available on Valkey {version}")
        server_path = f"{os.path.dirname(os.path.realpath(__file__))}/.build/binaries/{os.environ['SERVER_VERSION']}/valkey-server"
        clients = []
        ports = []
        for extra_args in ({}, target_args or {}):
            port = self.port_tracker.get_unused_port()
            args = {
                "loadmodule": os.getenv("MODULE_PATH"),
                "enable-debug-command": "yes",
                "cluster-enabled": "yes",
                "cluster-config-file": f"nodes-{port}.conf",
                "cluster-node-timeout": "5000",
                # A primary that gives away its last slot stays an empty primary, instead of becoming a replica of the new owner.
                "cluster-allow-replica-migration": "no",
            }
            args.update(extra_args)
            _, client = self.create_server(testdir=self.testdir, port=port, server_path=server_path, args=args)
            clients.append(client)
            ports.append(port)
        source, target = clients
        source.execute_command("CLUSTER", "ADDSLOTSRANGE", *ALL_SLOTS)
        target.execute_command("CLUSTER", "MEET", "127.0.0.1", ports[0])
        for client in clients:
            wait_for_equal(lambda: _text(client.execute_command("CLUSTER", "INFO")).count("cluster_state:ok"), 1, timeout=30)
            wait_for_equal(lambda: len(_text(client.execute_command("CLUSTER", "NODES")).strip().splitlines()), 2, timeout=30)
        return source, target

    def migration_states(self, client):
        states = []
        for job in client.execute_command("CLUSTER", "GETSLOTMIGRATIONS"):
            if isinstance(job, dict):
                fields = {_text(k): _text(v) for k, v in job.items()}
            else:
                fields = {_text(job[i]): _text(job[i + 1]) for i in range(0, len(job), 2)}
            states.append(fields.get("state"))
        return states

    def migrate_all_slots(self, source, target):
        """Moves every slot from source to target and waits until both nodes agree on the new owner."""
        target_id = _text(target.execute_command("CLUSTER", "MYID"))
        jobs_before = len(self.migration_states(source))
        assert source.execute_command("CLUSTER", "MIGRATESLOTS", "SLOTSRANGE", *ALL_SLOTS, "NODE", target_id) == b"OK"
        wait_for_true(lambda: len(self.migration_states(source)) > jobs_before
                      and self.migration_states(source)[0] in ("success", "failed", "canceled", "cancelled"), timeout=60)
        assert self.migration_states(source)[0] == "success"

        def owns_all_slots(client):
            for line in _text(client.execute_command("CLUSTER", "NODES")).strip().splitlines():
                parts = line.split()
                if parts[0] == target_id:
                    return parts[8:] == [f"{ALL_SLOTS[0]}-{ALL_SLOTS[1]}"]
            return False
        wait_for_true(lambda: owns_all_slots(source) and owns_all_slots(target), timeout=30)

    def document_value(self, i):
        shapes = [
            {"id": i, "name": f"user{i}", "tags": ["a", "b", f"c{i}"], "nested": {"x": {"y": {"z": [1, 2, {"k": None}]}}}},
            [i, i + 0.5, -i, 1e20, True, False, None, "s"],
            f'string {i} with "quotes", a \\ backslash, a\ttab and é中\U0001F600',
            i * 1234567,
            {},
            [],
            {"f": i / 7, "big": 12345678901234567890, "neg": -0.000001, "e": 1.5e300},
            {"a": [[[[[[i]]]]]], "b": {"c": {"d": {"e": {"f": "deep"}}}}},
        ]
        return shapes[i % len(shapes)]

    def load_documents(self, client):
        for i in range(NUM_DOCUMENTS):
            key = f"doc:{i}"
            assert client.execute_command("JSON.SET", key, "$", json.dumps(self.document_value(i))) == b"OK"
            if i % 4 == 0:
                assert client.execute_command("EXPIRE", key, 100000) == 1
        # A document that was built by updates, and a large one.
        assert client.execute_command("JSON.SET", "doc:updated", "$", '{"n":0,"list":[]}') == b"OK"
        for i in range(20):
            client.execute_command("JSON.NUMINCRBY", "doc:updated", "$.n", 1)
            client.execute_command("JSON.ARRAPPEND", "doc:updated", "$.list", json.dumps({"i": i}))
        assert client.execute_command("JSON.SET", "doc:large", "$", json.dumps(list(range(LARGE_ARRAY_LENGTH)))) == b"OK"
        client.execute_command("SET", "string-key", "value")

    def document_keys(self):
        return [f"doc:{i}" for i in range(NUM_DOCUMENTS)] + ["doc:updated", "doc:large"]

    def documents(self, client):
        """Returns {key: (JSON.GET reply, DEBUG DIGEST-VALUE, whether the key has a TTL)}."""
        result = {}
        for key in self.document_keys():
            result[key] = (client.execute_command("JSON.GET", key),
                           client.execute_command("DEBUG", "DIGEST-VALUE", key),
                           client.execute_command("TTL", key) > 0)
        return result

    def num_documents(self, client):
        """The module's count of documents, which is kept outside of the keyspace."""
        return int(client.info("json")["json_num_documents"])

    def test_atomic_slot_migration_moves_documents(self):
        source, target = self.start_cluster()
        self.load_documents(source)
        expected = self.documents(source)
        num_keys = len(self.document_keys())
        assert self.num_documents(source) == num_keys
        assert self.num_documents(target) == 0
        assert sum(1 for _, _, has_ttl in expected.values() if has_ttl) == NUM_DOCUMENTS // 4

        self.migrate_all_slots(source, target)

        # The target holds every document with the same content and TTL, and counts them.
        assert target.execute_command("DBSIZE") == num_keys + 1
        assert self.documents(target) == expected
        assert self.num_documents(target) == num_keys
        assert target.execute_command("JSON.ARRLEN", "doc:large") == LARGE_ARRAY_LENGTH
        assert target.execute_command("GET", "string-key") == b"value"
        # The source no longer holds or counts them, and redirects clients.
        wait_for_equal(lambda: source.execute_command("DBSIZE"), 0, timeout=30)
        wait_for_equal(lambda: self.num_documents(source), 0, timeout=30)
        with pytest.raises(ResponseError, match="MOVED"):
            source.execute_command("JSON.GET", "doc:0")

        # Documents that arrived through a migration can be written to, and can be migrated again.
        assert target.execute_command("JSON.NUMINCRBY", "doc:updated", "$.n", 5) == b"[25]"
        assert target.execute_command("JSON.SET", "doc:0", "$.added", '"after-migration"') == b"OK"
        expected = self.documents(target)
        self.migrate_all_slots(target, source)
        assert source.execute_command("DBSIZE") == num_keys + 1
        assert self.documents(source) == expected
        assert self.num_documents(source) == num_keys
        assert source.execute_command("JSON.GET", "doc:0", "$.added") == b'["after-migration"]'
        wait_for_equal(lambda: self.num_documents(target), 0, timeout=30)

    def test_atomic_slot_migration_cancelled(self):
        """A migration that is cancelled after the target loaded the documents leaves nothing behind on the target."""
        source, target = self.start_cluster()
        self.load_documents(source)
        expected = self.documents(source)
        num_keys = len(self.document_keys())
        target_id = _text(target.execute_command("CLUSTER", "MYID"))

        source.execute_command("DEBUG", "SLOTMIGRATION", "PREVENT-PAUSE", "1")
        assert source.execute_command("CLUSTER", "MIGRATESLOTS", "SLOTSRANGE", *ALL_SLOTS, "NODE", target_id) == b"OK"
        wait_for_true(lambda: self.migration_states(source)[0] == "waiting-to-pause", timeout=60)
        # The target has loaded the documents, and counts them, before it owns the slots.
        wait_for_equal(lambda: self.num_documents(target), num_keys, timeout=30)
        assert source.execute_command("CLUSTER", "CANCELSLOTMIGRATIONS") == b"OK"
        wait_for_true(lambda: self.migration_states(source)[0] not in ("waiting-to-pause", "success"), timeout=60)
        source.execute_command("DEBUG", "SLOTMIGRATION", "PREVENT-PAUSE", "0")

        wait_for_equal(lambda: target.execute_command("DBSIZE"), 0, timeout=30)
        wait_for_equal(lambda: self.num_documents(target), 0, timeout=30)
        assert self.documents(source) == expected
        assert self.num_documents(source) == num_keys

        # The same slots can be migrated afterwards.
        self.migrate_all_slots(source, target)
        assert self.documents(target) == expected
        assert self.num_documents(target) == num_keys

    def test_atomic_slot_migration_to_target_with_lower_document_size_limit(self):
        """
        The target applies the documents as commands. Like commands from a primary, they are not
        held to json.max-document-size, so a target with a lower limit than the source loses nothing.
        """
        source, target = self.start_cluster(target_args={"json.max-document-size": "1024"})
        self.load_documents(source)
        expected = self.documents(source)
        num_keys = len(self.document_keys())

        self.migrate_all_slots(source, target)

        assert self.documents(target) == expected
        assert self.num_documents(target) == num_keys
        # The limit still holds for clients of the target.
        with pytest.raises(ResponseError, match="limit"):
            target.execute_command("JSON.SET", "doc:too-large", "$", json.dumps(list(range(LARGE_ARRAY_LENGTH))))

    def test_atomic_slot_migration_to_target_with_lower_path_limit(self):
        """
        Unlike json.max-document-size, json.max-path-limit also holds for commands from a migration, as it
        does for commands from a primary. A target that cannot hold a document fails the migration, and
        the source keeps the slots and every document.
        """
        source, target = self.start_cluster(target_args={"json.max-path-limit": "16"})
        self.load_documents(source)
        deep_document = "[" * 32 + "]" * 32
        assert source.execute_command("JSON.SET", "doc:deep", "$", deep_document) == b"OK"
        expected = self.documents(source)
        num_keys = len(self.document_keys()) + 1
        target_id = _text(target.execute_command("CLUSTER", "MYID"))

        assert source.execute_command("CLUSTER", "MIGRATESLOTS", "SLOTSRANGE", *ALL_SLOTS, "NODE", target_id) == b"OK"
        for client in (source, target):
            wait_for_true(lambda: self.migration_states(client) == ["failed"], timeout=60)

        # The target dropped what it had loaded, and the source still owns and holds everything.
        wait_for_equal(lambda: target.execute_command("DBSIZE"), 0, timeout=30)
        wait_for_equal(lambda: self.num_documents(target), 0, timeout=30)
        assert self.documents(source) == expected
        assert source.execute_command("JSON.GET", "doc:deep") == deep_document.encode()
        assert self.num_documents(source) == num_keys

        # The same slots can be migrated once the target accepts the document.
        target.execute_command("CONFIG", "SET", "json.max-path-limit", 128)
        self.migrate_all_slots(source, target)
        assert self.documents(target) == expected
        assert target.execute_command("JSON.GET", "doc:deep") == deep_document.encode()
        assert self.num_documents(target) == num_keys
