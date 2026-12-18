# Copyright 2021 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import atexit
import sys
import socket
import os
import threading
from datetime import datetime
from urllib.parse import urlparse
import emoji
import logging
from logging.config import dictConfig
import requests
from requests.adapters import HTTPAdapter
from urllib3 import Retry
# gRPC stuff
import grpc
import whereami_pb2
import whereami_pb2_grpc

METADATA_URL = 'http://metadata.google.internal/computeMetadata/v1/'
METADATA_HEADERS = {'Metadata-Flavor': 'Google'}
METADATA_TIMEOUT = float(os.getenv('METADATA_TIMEOUT', '2.0'))
BACKEND_TIMEOUT = float(os.getenv('BACKEND_TIMEOUT', '5.0'))
GRPC_SECURE_PORTS = ('443', '8443') # when using gRPC, this list is checked when determining to use a secure or insecure channel

# Only fetch the specific metadata attributes needed rather than ?recursive=true
METADATA_FIELDS = {
    'project_id': 'project/project-id',
    'zone': 'instance/zone',
    'cluster_name': 'instance/attributes/cluster-name',
    'gce_instance_id': 'instance/id',
    'gce_service_account': 'instance/service-accounts/default/email',
}

# set up logging
dictConfig({
    'version': 1,
    'formatters': {'default': {
        'format': '[%(asctime)s] %(levelname)s in %(module)s: %(message)s',
    }},
    'handlers': {'wsgi': {
        'class': 'logging.StreamHandler',
        'stream': 'ext://sys.stdout',
        'formatter': 'default'
    }},
    'root': {
        'level': 'INFO',
        'handlers': ['wsgi']
    }
})

# set up emoji list
emoji_list = list(emoji.EMOJI_DATA.keys())


class WhereamiPayload(object):

    def __init__(self):

        self.gce_metadata = {} # caches only the specific GCE metadata attributes needed

        # configure retries for GCE metadata GET
        # we're doing this because, on GKE, metadata endpoint can take a few seconds to be available
        # see https://cloud.google.com/kubernetes-engine/docs/how-to/workload-identity#limitations
        session = requests.Session()
        adapter = HTTPAdapter(max_retries=Retry(connect=3, read=3, other=3, total=3, backoff_factor=1))
        session.mount("http://", adapter)
        session.mount("https://", adapter)

        for field, path in METADATA_FIELDS.items():
            try:
                r = session.get(
                    METADATA_URL + path,
                    headers=METADATA_HEADERS,
                    timeout=METADATA_TIMEOUT,
                    allow_redirects=False,
                )
                if r.ok:
                    val = r.text.strip()
                    if field == 'zone':
                        val = val.split('/')[-1]
                    self.gce_metadata[field] = val
            except requests.RequestException:
                logging.warning("Unable to access GCE metadata endpoint for %s.", field)
                if field == 'project_id':
                    # Metadata server is unreachable; skip remaining metadata lookups
                    break

        if self.gce_metadata:
            logging.info("Successfully accessed GCE metadata endpoint.")
        else:
            logging.warning("Unable to access GCE metadata endpoint.")

        # Persistent HTTP session for connection pooling to backend services
        self._http_session = requests.Session()
        http_adapter = HTTPAdapter(pool_connections=16, pool_maxsize=32)
        self._http_session.mount("http://", http_adapter)
        self._http_session.mount("https://", http_adapter)

        # Thread-safe cache of long-lived gRPC channels/stubs per backend target
        self._grpc_channels = {}
        self._grpc_lock = threading.Lock()
        atexit.register(self.close)

    def close(self):
        """Close pooled HTTP session and cached gRPC channels cleanly on shutdown."""
        try:
            self._http_session.close()
        except Exception:
            pass
        with self._grpc_lock:
            for channel, _ in self._grpc_channels.values():
                try:
                    channel.close()
                except Exception:
                    pass
            self._grpc_channels.clear()

    def _get_grpc_stub(self, backend_service):
        """Return a cached, thread-safe gRPC stub for backend_service."""
        with self._grpc_lock:
            cached = self._grpc_channels.get(backend_service)
            if cached is not None:
                return cached[1]

            port = self._extract_grpc_port(backend_service)
            if port in GRPC_SECURE_PORTS:
                logging.info("Using gRPC secure channel for %s.", backend_service)
                channel = grpc.secure_channel(
                    backend_service, grpc.ssl_channel_credentials()
                )
            else:
                logging.info("Using gRPC insecure channel for %s.", backend_service)
                channel = grpc.insecure_channel(backend_service)

            stub = whereami_pb2_grpc.WhereamiStub(channel)
            self._grpc_channels[backend_service] = (channel, stub)
            return stub

    @staticmethod
    def _extract_grpc_port(target):
        """Safely extract port string from host:port or [ipv6]:port."""
        if not target:
            return None
        if target.startswith('['):
            _, _, remainder = target.partition(']')
            if remainder.startswith(':'):
                return remainder[1:]
            return None
        if ':' in target:
            return target.rsplit(':', 1)[1]
        return None

    def build_payload(self, request_headers):
        # Always use a fresh per-request dictionary to prevent cross-request data leakage
        payload = {}

        # header propagation for HTTP calls to downward services
        # for Istio / Anthos Service Mesh
        def getForwardHeaders(request_headers):
            headers = {}
            if not request_headers:
                return headers
            incoming_headers = ['x-request-id',
                                'x-b3-traceid',
                                'x-b3-spanid',
                                'x-b3-parentspanid',
                                'x-b3-sampled',
                                'x-b3-flags',
                                'x-ot-span-context',
                                'x-cloud-trace-context',
                                'traceparent',
                                'grpc-trace-bin'
                                ]

            for ihdr in incoming_headers:
                val = request_headers.get(ihdr)
                if val is not None:
                    headers[ihdr] = val

            return headers

        # call HTTP backend (expect JSON response)
        def call_http_backend(backend_service):
            if not backend_service:
                return None

            parsed = urlparse(backend_service)
            if parsed.scheme not in ('http', 'https') or not parsed.netloc:
                logging.warning("Rejected invalid HTTP backend URL scheme or host.")
                return None

            try:
                r = self._http_session.get(
                    backend_service,
                    headers=getForwardHeaders(request_headers),
                    timeout=BACKEND_TIMEOUT,
                    allow_redirects=False,
                )
                if r.ok:
                    backend_result = r.json()
                else:
                    backend_result = None
            except Exception as exc:
                logging.warning("Unable to capture HTTP backend result: %s", type(exc).__name__)
                backend_result = None

            return backend_result

        # call gRPC backend
        def call_grpc_backend(backend_service):
            if not backend_service:
                return None

            try:
                stub = self._get_grpc_stub(backend_service)
                backend_result = stub.GetPayload(
                    whereami_pb2.Empty(), timeout=BACKEND_TIMEOUT
                )

            except Exception as exc:
                backend_result = None
                logging.warning("Unable to capture backend result: %s", type(exc).__name__)

            return backend_result

        # grab info from cached GCE metadata
        if self.gce_metadata:
            logging.info("Found cached GCE metadata.")
            for key in ('project_id', 'zone', 'cluster_name', 'gce_instance_id', 'gce_service_account'):
                if key in self.gce_metadata:
                    payload[key] = self.gce_metadata[key]
        else:
            logging.warning("GCE metadata unavailable.")

        # get node name via downward API
        if os.getenv('NODE_NAME'):
            payload['node_name'] = os.getenv('NODE_NAME')
        else:
            logging.warning("Unable to capture node name.")

        # get host header (HTTP mode only)
        if request_headers is not None:
            try:
                host_header = request_headers.get('host')
                if host_header is not None:
                    payload['host_header'] = host_header
            except Exception:
                logging.warning("Unable to capture host header.")

        # get pod name, emoji & datetime
        hostname = socket.gethostname()
        payload['pod_name'] = hostname
        payload['pod_name_emoji'] = emoji_list[hash(
            hostname) % len(emoji_list)]
        payload['timestamp'] = datetime.now().replace(
            microsecond=0).isoformat()

        # get namespace, pod ip, and pod service account via downward API
        if os.getenv('POD_NAMESPACE'):
            payload['pod_namespace'] = os.getenv('POD_NAMESPACE')
        else:
            logging.warning("Unable to capture pod namespace.")

        if os.getenv('POD_IP'):
            payload['pod_ip'] = os.getenv('POD_IP')
        else:
            logging.warning("Unable to capture pod IP address.")

        if os.getenv('POD_SERVICE_ACCOUNT'):
            payload['pod_service_account'] = os.getenv(
                'POD_SERVICE_ACCOUNT')
        else:
            logging.warning("Unable to capture pod KSA.")

        # get the whereami METADATA envvar
        if os.getenv('METADATA'):
            payload['metadata'] = os.getenv('METADATA')
        else:
            logging.warning("Unable to capture metadata environment variable.")

        # should we call a backend service?
        if os.getenv('BACKEND_ENABLED') == 'True':

            backend_service = os.getenv('BACKEND_SERVICE')
            logging.info("Attempting to call %s", backend_service)

            if os.getenv('GRPC_ENABLED') == "True":

                backend_result = call_grpc_backend(backend_service)

                if backend_result:

                    payload['backend_result'] = backend_result

            else:

                payload['backend_result'] = call_http_backend(backend_service)

        echo_headers = os.getenv('ECHO_HEADERS')

        if echo_headers == 'True' and request_headers is not None:

            try:

                payload['headers'] = {k: v for k, v in request_headers.items()}

            except Exception:

                logging.warning("Unable to capture inbound headers.")

        return payload
