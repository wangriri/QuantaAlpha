import unittest

import quantaalpha.pipeline.loop as loop_module


class WorkflowResumeTest(unittest.TestCase):
    def test_stop_check_allows_unpickled_session_without_module_global(self):
        previous = loop_module.__dict__.pop("STOP_EVENT", None)

        class Session:
            @loop_module.stop_event_check
            def step(self):
                return "continued"

        try:
            self.assertEqual(Session().step(), "continued")
        finally:
            if previous is not None:
                loop_module.STOP_EVENT = previous


if __name__ == "__main__":
    unittest.main()
