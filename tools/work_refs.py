"""Closed production and explicitly selected synthetic Git origins."""
import os
import sys

TEST_REPO = 'venomenon328/picross-remote-test'
TEST_ID = 1470169013
TEST_JOB = 'pz-remote-t02'


def fixture_job(job):
    return job in (TEST_JOB, 'pz-recovery-a01-939', 'pz-recovery-a01-939-r2')


FIXTURE = not getattr(sys, 'frozen', False) and (os.environ.get('PICROSS_PW_REMOTE_TEST') == '1' or
           os.environ.get('GITHUB_ACTIONS') == 'true' and os.environ.get('GITHUB_REPOSITORY') == TEST_REPO and
           os.environ.get('GITHUB_REPOSITORY_ID') == str(TEST_ID))
REPOSITORY = TEST_REPO if FIXTURE else 'venomenon328/picross'
CLEAN_MAIN = ('7d045d1ca5b49a44c1cc6eb28ddba756b8f0b69d' if FIXTURE else
              '9f23a7f9e2d0d4c64b96cd1bc5b709e63f8ccfb0')
