"""Options several commands take: the checks before and after a start, and the unverified Composer pin."""


def _add_post_check_options(parser):
    """The opt-in ``check`` once the deploy is healthy (``COMPOSER_POST_CHECK``)."""
    post_check = parser.add_mutually_exclusive_group()
    post_check.add_argument(
        "--post-check",
        dest="post_check",
        action="store_const",
        const="report",
        help=(
            "Once the deploy is healthy, run 'check' and change nothing: a FAIL makes this "
            "run exit 3, WARNs are printed (overrides COMPOSER_POST_CHECK)"
        ),
    )
    post_check.add_argument(
        "--post-check-fix",
        dest="post_check",
        action="store_const",
        const="fix",
        help=(
            "Once the deploy is healthy, run 'check --fix -y': it can rewrite stack files and "
            "recreate services; a FAIL left after it makes this run exit 3"
        ),
    )
    post_check.add_argument(
        "--no-post-check",
        dest="post_check",
        action="store_const",
        const="off",
        help="Do not run the post-deploy check, whatever COMPOSER_POST_CHECK says",
    )


def _add_pre_check_option(parser):
    parser.add_argument(
        "--no-pre-check",
        dest="no_pre_check",
        action="store_true",
        help="Start without the check that comes before every start (COMPOSER_PRE_CHECK=on|report|off)",
    )


def _add_pin_options(parser):
    parser.add_argument(
        "--allow-unverified-composer",
        action="store_true",
        help=(
            "When GitHub or Sigstore cannot be reached, pin the registry's digest for the "
            "release's own tag instead of refusing (never overrides a signature that fails)"
        ),
    )
