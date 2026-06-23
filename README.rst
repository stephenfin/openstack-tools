openstack tools
================

Personal scripts for bulk OpenStack development tasks.

Scripts
-------

add-python-next-jobs.py
~~~~~~~~~~~~~~~~~~~~~~~

Bulk-adds the ``openstack-python3-next-jobs`` Zuul template to OpenStack project repos.
For each selected repo it: fetches the latest changes, creates a ``python-next-jobs``
worktree, runs ``pre-commit autoupdate``, inserts the template into the Zuul config, and
submits the result for Gerrit review with ``git review -y``.

Repos are sourced from the ``governance`` repo's ``reference/projects.yaml`` and can be
scoped to a whole team or to specific deliverables. Processing happens in parallel;
an interactive checkbox lets you deselect repos before work begins, and a confirmation
prompt is shown before reviews are submitted.

Usage:

.. code-block:: shell

    # All repos owned by a team
    uv run add-python-next-jobs.py ~/Development/openstack --org oslo

    # One or more specific deliverables
    uv run add-python-next-jobs.py ~/Development/openstack --deliverable oslo.messaging oslo.config

    # Increase parallelism; enable debug logging
    uv run add-python-next-jobs.py ~/Development/openstack --org oslo --workers 8 -v
