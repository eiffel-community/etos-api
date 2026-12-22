# Copyright Axis Communications AB.
#
# For a full list of individual contributors, please see the commit history.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Abort markers for keyed start requests that may still be running."""

import logging
from datetime import datetime, timedelta, timezone

from etos_lib.kubernetes import Kubernetes
from etos_lib.kubernetes import TestRun as TestRunClient
from kubernetes import client as k8s
from kubernetes.client.exceptions import ApiException

START_KEY_LABEL = "etos.eiffel-community.github.io/start-key"
START_ABORT_LABEL = "etos.eiffel-community.github.io/start-abort"
MARKER_PREFIX = "etos-start-abort-"
# Clients use a fresh key per start, so the marker only has to outlive any start request
# and its retries. Expired markers are removed when the next abort request comes in.
MARKER_TTL = timedelta(hours=24)
HOLDER_IDENTITY = "etos-api/abort"


class StartAbort:
    """Abort a keyed start request, whether or not its TestRun exists yet.

    An abort writes a Lease marker before deleting TestRuns with the start key label.
    A start request checks the marker before and after creating its TestRun, so either
    the abort sees and deletes the TestRun, or the start sees the marker and removes it.
    """

    logger = logging.getLogger(__name__)

    def __init__(self, key_hash: str):
        """Initialize the marker for a hashed idempotency key.

        :param key_hash: Hash of the idempotency key, as used in the TestRun name.
        """
        self.key_hash = key_hash
        self.name = f"{MARKER_PREFIX}{key_hash}"
        self.kubernetes = Kubernetes(version="v1beta1")
        self.leases = k8s.CoordinationV1Api()

    def abort(self) -> None:
        """Mark the start as aborted and delete any TestRun it created."""
        now = datetime.now(timezone.utc)
        lease = k8s.V1Lease(
            metadata=k8s.V1ObjectMeta(
                name=self.name,
                labels={START_KEY_LABEL: self.key_hash, START_ABORT_LABEL: "true"},
            ),
            spec=k8s.V1LeaseSpec(
                holder_identity=HOLDER_IDENTITY,
                acquire_time=now,
                lease_duration_seconds=int(MARKER_TTL.total_seconds()),
            ),
        )
        try:
            self.leases.create_namespaced_lease(self.kubernetes.namespace, lease)
        except ApiException as exception:
            if exception.status != 409:
                raise
        self.delete_testruns()
        self._delete_expired(now)

    def aborted(self) -> bool:
        """Check whether an abort has been requested for this start.

        Read errors other than 404 are logged and treated as "not aborted" so that a
        missing permission (e.g. an older controller) does not break start requests.

        :return: True if an unexpired abort marker exists.
        """
        try:
            lease = self.leases.read_namespaced_lease(self.name, self.kubernetes.namespace)
        except ApiException as exception:
            if exception.status != 404:
                self.logger.warning("Could not read abort marker %r: %s", self.name, exception)
            return False
        return not _expired(lease, datetime.now(timezone.utc))

    def delete_testruns(self) -> None:
        """Delete all TestRuns created by this start request."""
        testrun_client = TestRunClient(self.kubernetes)
        testrun_client.client.delete(
            namespace=testrun_client.namespace,
            label_selector=f"{START_KEY_LABEL}={self.key_hash}",
        )  # type: ignore

    def _delete_expired(self, now: datetime) -> None:
        """Remove expired abort markers. Failures are logged, not raised."""
        try:
            leases = self.leases.list_namespaced_lease(
                self.kubernetes.namespace, label_selector=f"{START_ABORT_LABEL}=true"
            )
            for lease in leases.items:
                if _expired(lease, now):
                    self.leases.delete_namespaced_lease(
                        lease.metadata.name, self.kubernetes.namespace
                    )
        except ApiException as exception:
            self.logger.warning("Could not clean up expired abort markers: %s", exception)


def _expired(lease: k8s.V1Lease, now: datetime) -> bool:
    """Check whether an abort marker has expired.

    :param lease: Abort marker.
    :param now: Current time.
    :return: True if the lease duration has passed since the marker was written.
    """
    spec = lease.spec
    if spec is None or spec.acquire_time is None or spec.lease_duration_seconds is None:
        return False
    return spec.acquire_time + timedelta(seconds=spec.lease_duration_seconds) < now
