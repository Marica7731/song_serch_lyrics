import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import benchmark_asr_hosts as benchmark


class BenchmarkAsrHostsTests(unittest.TestCase):
    def test_quantile_samples_are_distinct_and_ordered_by_requested_quantile(self):
        inventory = [(Path(f"sample-{index}.wav"), float(index)) for index in range(1, 10)]

        selected = benchmark.select_quantile_samples(inventory)

        self.assertEqual([duration for _path, duration in selected], [3.0, 5.0, 7.0])
        self.assertEqual(len({path for path, _duration in selected}), 3)

    def test_remote_command_scopes_every_cache_and_has_exit_trap(self):
        command = benchmark._remote_command(benchmark.REMOTE_HOSTS[1], "0123456789abcdef")

        self.assertIn('trap cleanup EXIT HUP INT TERM', command)
        self.assertIn('rm -rf -- "$task"', command)
        self.assertIn('HOME="$task/home"', command)
        self.assertIn('HF_HOME="$task/hf"', command)
        self.assertIn('PIP_CACHE_DIR="$task/pip-cache"', command)
        self.assertIn('TORCH_HOME="$task/torch-cache"', command)
        self.assertIn('cat > input.tar', command)

    def test_duration_allocator_uses_slower_host_only_when_it_reduces_finish_time(self):
        summaries = {
            "fast": {
                "steady_audio_per_wall_second": 10.0,
                "estimated_fixed_startup_seconds": 1.0,
            },
            "slow": {
                "steady_audio_per_wall_second": 1.0,
                "estimated_fixed_startup_seconds": 100.0,
            },
        }

        small = benchmark.allocate_by_predicted_finish([10.0, 10.0], summaries, ("fast", "slow"))
        large = benchmark.allocate_by_predicted_finish([1000.0] * 20, summaries, ("fast", "slow"))

        self.assertEqual(small["assignments"]["slow"]["tasks"], 0)
        self.assertGreater(large["assignments"]["slow"]["tasks"], 0)


if __name__ == "__main__":
    unittest.main()
