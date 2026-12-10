import json
import os
import unittest

import boto3
import mock
from botocore.exceptions import ClientError

try:
    from mock import patch
except ImportError:
    from unittest.mock import patch

from zappa.asynchronous import (
    AsyncException,
    LambdaAsyncResponse,
    SnsAsyncResponse,
    get_func_task_path,
    import_and_get_task,
    run_message,
)
from zappa.utilities import UnserializableJsonError


class TestZappa(unittest.TestCase):
    def setUp(self):
        self.sleep_patch = mock.patch("time.sleep", return_value=None)
        # Tests expect us-east-1.
        # If the user has set a different region in env variables, we set it aside for now and use us-east-1
        self.users_current_region_name = os.environ.get("AWS_DEFAULT_REGION", None)
        os.environ["AWS_DEFAULT_REGION"] = "us-east-1"
        if not os.environ.get("PLACEBO_MODE") == "record":
            self.sleep_patch.start()

    def tearDown(self):
        if not os.environ.get("PLACEBO_MODE") == "record":
            self.sleep_patch.stop()
        del os.environ["AWS_DEFAULT_REGION"]
        if self.users_current_region_name is not None:
            # Give the user their AWS region back, we're done testing with us-east-1.
            os.environ["AWS_DEFAULT_REGION"] = self.users_current_region_name

    ##
    # Sanity Tests
    ##

    def test_test(self):
        self.assertTrue(True)
        self.assertFalse(False)

    def test_nofails_classes(self):
        boto_session = boto3.Session(region_name=os.environ["AWS_DEFAULT_REGION"])

        a = AsyncException()
        l = LambdaAsyncResponse(boto_session=boto_session)
        # s = SnsAsyncResponse()
        s = SnsAsyncResponse(arn="arn:abc:def", boto_session=boto_session)

    def test_task_minor_invokes_the_minor_alias(self):
        from zappa.asynchronous import task_minor

        with mock.patch.dict(os.environ, {"AWS_LAMBDA_FUNCTION_NAME": "app-prod"}):

            @task_minor
            def wait_for_network(a):
                return a

            @task_minor(capture_response=True)
            def with_arguments(a):
                return a

            with mock.patch("zappa.asynchronous.LambdaAsyncResponse") as response:
                with mock.patch.dict("zappa.asynchronous.ASYNC_CLASSES", {"lambda": response}):
                    wait_for_network(1)
                    self.assertEqual(response.call_args.kwargs["lambda_function_name"], "app-prod:minor")
                    with_arguments(1)
                    self.assertTrue(response.call_args.kwargs["capture_response"])

                    # A stage without the alias runs the task in the function itself instead of losing it
                    error = {"Error": {"Code": "ResourceNotFoundException", "Message": "no alias"}}
                    response.return_value.send.side_effect = [ClientError(error, "Invoke"), "sent"]
                    self.assertEqual(wait_for_network(1), "sent")
                    self.assertEqual(response.call_args.kwargs["lambda_function_name"], "app-prod")
            self.assertEqual(wait_for_network.sync(3), 3)

        # Outside Lambda there is no function to invoke: it runs in place, like task()
        @task_minor
        def local(a):
            return a

        self.assertEqual(local(2), 2)

    def test_run_message_logs_task_path_and_duration_without_arguments(self):
        message = {"task_path": "tests.test_async.sum", "args": [["secret"]], "kwargs": {"start": "secret"}}
        with patch("zappa.asynchronous.import_and_get_task", return_value=lambda *args, **kwargs: "done"):
            with self.assertLogs("zappa.asynchronous", level="INFO") as logs:
                self.assertEqual(run_message(message), "done")
        self.assertEqual(len(logs.records), 1)
        entry = json.loads(logs.records[0].getMessage())
        self.assertEqual(set(entry), {"type", "task_path", "duration_ms", "ok"})
        self.assertEqual((entry["type"], entry["task_path"], entry["ok"]), ("task", "tests.test_async.sum", True))
        self.assertGreaterEqual(entry["duration_ms"], 0)
        self.assertNotIn("secret", logs.output[0])

    def test_run_message_logs_failed_task_and_reraises(self):
        def broken(*args, **kwargs):
            raise ValueError("boom")

        message = {"task_path": "tests.test_async.broken", "args": [], "kwargs": {}}
        with patch("zappa.asynchronous.import_and_get_task", return_value=broken):
            with self.assertLogs("zappa.asynchronous", level="INFO") as logs:
                with self.assertRaises(ValueError):
                    run_message(message)
        self.assertEqual(json.loads(logs.records[0].getMessage())["ok"], False)

    def test_clients_are_created_lazily_and_cached(self):
        import zappa.asynchronous as asynchronous

        with mock.patch.dict(asynchronous._clients, clear=True), mock.patch("boto3.Session") as session:
            self.assertEqual(session.call_count, 0)
            first = asynchronous.LAMBDA_CLIENT
            self.assertIs(first, asynchronous._get_client("lambda"))
            session.return_value.client.assert_called_once_with("lambda")
            asynchronous.DYNAMODB_CLIENT
            self.assertEqual(session.call_count, 1)  # one session shared by all clients
        with self.assertRaises(AttributeError):
            asynchronous.NOT_A_CLIENT

    def test_nofails_funcs(self):
        funk = import_and_get_task("tests.test_app.async_me")
        get_func_task_path(funk)
        self.assertEqual(funk.__name__, "async_me")

    ##
    # Functional tests
    ##
    def test_sync_call(self):
        funk = import_and_get_task("tests.test_app.async_me")
        self.assertEqual(funk.sync("123"), "run async when on lambda 123")

    def test_async_call_with_defaults(self):
        """Change a task's asynchronousity at runtime."""
        # Import the task first to make sure it is decorated whilst the
        # environment is unpatched.
        async_me = import_and_get_task("tests.test_app.async_me")
        lambda_async_mock = mock.Mock()
        lambda_async_mock.return_value.send.return_value = "Running async!"
        with mock.patch.dict("zappa.asynchronous.ASYNC_CLASSES", {"lambda": lambda_async_mock}):
            # First check that it still runs synchronously by default
            self.assertEqual(async_me("123"), "run async when on lambda 123")

            # Now patch the environment to make it look like we are running on
            # AWS Lambda
            options = {
                "AWS_LAMBDA_FUNCTION_NAME": "MyLambda",
                "AWS_REGION": "us-east-1",
            }
            with mock.patch.dict(os.environ, options):
                self.assertEqual(async_me("qux"), "Running async!")

        # And check the dispatching class got called correctly
        lambda_async_mock.assert_called_once()
        lambda_async_mock.assert_called_with(
            aws_region="us-east-1",
            capture_response=False,
            lambda_function_name="MyLambda",
        )
        lambda_async_mock.return_value.send.assert_called_with(get_func_task_path(async_me), ("qux",), {})

    def test_async_call_arg_not_json_serializable(self):
        """Exception is raised when calling an async function locally (not on aws)"""
        async_me = import_and_get_task("tests.test_app.async_me")
        unserializable_object = object()
        with self.assertRaises(UnserializableJsonError):
            async_me(unserializable_object)
