import runpy
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

# server.py reads its config at import time
with mock.patch(
    "builtins.open",
    mock.mock_open(
        read_data='[{"container_name": "app",'
        ' "source_folder": "/s", "destination_folder": "/d", "retention_days": 7}]'
    ),
):
    import server


class TokenTest(unittest.TestCase):
    def post(self, token, headers=None, path="/backup/app"):
        with (
            mock.patch.object(server, "BACKUP_TOKEN", token),
            mock.patch.object(server, "backup_container", return_value=True),
        ):
            return server.app.test_client().post(path, headers=headers).status_code

    def test_post_requires_the_token_when_set(self):
        self.assertEqual(self.post("s3cret"), 401)
        self.assertEqual(self.post("s3cret", path="/backup"), 401)
        self.assertEqual(self.post("s3cret", {"Authorization": "Bearer wrong"}), 401)
        self.assertEqual(self.post("s3cret", {"Authorization": "Bearer \xe9"}), 401)
        self.assertEqual(self.post("s3cret", {"Authorization": "Bearer s3cret"}), 202)

    def test_post_is_open_without_a_token(self):
        self.assertEqual(self.post(""), 202)

    def test_status_stays_open(self):
        with (
            mock.patch.object(server, "BACKUP_TOKEN", "s3cret"),
            mock.patch.object(server, "read_local_result", return_value={"status": "success"}),
        ):
            self.assertEqual(server.app.test_client().get("/status").status_code, 200)


class FailureTest(unittest.TestCase):
    def test_hub_sends_the_token_and_reports_a_spoke_that_rejects_it(self):
        done = threading.Event()
        rejected = server.requests.Response()
        rejected.status_code = 401
        with (
            mock.patch.object(server, "MODE", "hub"),
            mock.patch.object(server, "BACKUP_TOKEN", "s3cret"),
            mock.patch.object(server, "spokes", [{"url": "http://spoke"}]),
            mock.patch.object(server, "backup_container", return_value=True),
            mock.patch.object(server.requests, "post", return_value=rejected) as post,
            mock.patch.object(
                server, "write_result", side_effect=lambda *_: done.set()
            ) as write_result,
        ):
            server.app.test_client().post("/backup", headers={"Authorization": "Bearer s3cret"})
            self.assertTrue(done.wait(5))
        self.assertEqual(post.call_args.kwargs["headers"], {"Authorization": "Bearer s3cret"})
        write_result.assert_called_once_with("failed", ["http://spoke"], ["app"])

    def run_script(self, client, source, dest):
        argv = ["backup_container.py", "app", source, dest, "-1"]
        with mock.patch("docker.from_env", return_value=client), mock.patch("sys.argv", argv):
            runpy.run_path("backup_container.py", run_name="__main__")

    def test_failed_archive_exits_with_an_error_after_restarting_the_container(self):
        client = mock.MagicMock()
        with tempfile.TemporaryDirectory() as dest:
            old = Path(dest, "app_backup_2000-01-01.tar.gz")
            old.touch()
            with self.assertRaises(OSError):
                self.run_script(client, "/does/not/exist", dest)
            # Retention must not delete good backups when the new one failed
            self.assertTrue(old.exists())
        client.containers.get.return_value.start.assert_called_once()

    def test_failed_restart_exits_with_an_error(self):
        client = mock.MagicMock()
        client.containers.get.return_value.start.side_effect = RuntimeError("no start")
        with (
            tempfile.TemporaryDirectory() as dest,
            mock.patch("tarfile.open"),
            mock.patch("shutil.copy"),
            self.assertRaisesRegex(RuntimeError, "no start"),
        ):
            self.run_script(client, "/source", dest)

    def test_failed_copy_removes_the_temporary_archive(self):
        with (
            tempfile.TemporaryDirectory() as dest,
            mock.patch("tarfile.open"),
            mock.patch("shutil.copy", side_effect=OSError("remote down")),
            mock.patch.object(Path, "unlink", autospec=True) as unlink,
            self.assertRaisesRegex(OSError, "remote down"),
        ):
            self.run_script(mock.MagicMock(), "/source", dest)
        self.assertEqual(unlink.call_args.args[0].parent, Path("/app"))


if __name__ == "__main__":
    unittest.main()
