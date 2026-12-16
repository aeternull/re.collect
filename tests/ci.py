"""Run each CI suite strictly. Local unittest discovery still permits optional skips."""

import argparse
import unittest

from tests.test_build_release import CanonicalBuildTests


class RuntimeLoader(unittest.TestLoader):
    def getTestCaseNames(self, testCaseClass):
        if testCaseClass is CanonicalBuildTests:
            return []  # Owned by the Debian packages job.
        return super().getTestCaseNames(testCaseClass)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("suite", choices=("runtime", "packages"))
    args = parser.parse_args()
    if args.suite == "packages":
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(CanonicalBuildTests)
    else:
        suite = RuntimeLoader().discover(".")
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.testsRun or result.skipped:
        parser.error("CI requires a nonempty suite with no skipped tests")
    if not result.wasSuccessful():
        raise SystemExit(1)


if __name__ == "__main__":
    main()
