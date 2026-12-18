"""Already-started staged output survives listener shutdown."""

import http.client
import threading
from pathlib import Path

import pytest

from tests.ipp_wire import response_groups
from tests.test_ipp_behavior import _post
from tests.test_ipp_conformance import packet
from tests.test_ipp_conformance import pdf_document as pdf_document
from tests.test_resource_lifetimes import resource_servers as resource_servers


@pytest.mark.parametrize("operation", [6, 0x3B])
def test_shutdown_waits_for_staged_output_and_preserves_its_completion_response(
    resource_servers, pdf_document, operation
):
    started, release, stopped, closed = (threading.Event() for _ in range(4))
    documents = []

    def spool(path, printer, **options):
        documents.append(Path(path))
        assert Path(path).read_bytes() == pdf_document
        started.set()
        assert release.wait(timeout=3)

    def stop():
        server.shutdown()
        stopped.set()
        server.server_close()
        closed.set()

    server = resource_servers(spool)
    address = server.server_address
    header, groups = response_groups(_post(address, packet(5)))
    assert header[2] == 0
    identifier = groups[2]["job-id"][1][0]
    target = (("job-id", identifier, 0x21),)
    if operation == 0x3B:
        header, _ = response_groups(
            _post(
                address,
                packet(6, operation_attributes=(*target, ("last-document", False, 0x22)), document=pdf_document),
            )
        )
        assert header[2] == 0
    request = (
        packet(6, operation_attributes=(*target, ("last-document", True, 0x22)), document=pdf_document)
        if operation == 6
        else packet(0x3B, operation_attributes=target)
    )
    client = http.client.HTTPConnection(address[0], address[1], timeout=3)
    stopper = threading.Thread(target=stop)
    try:
        client.request("POST", "/ipp/print", request)
        assert started.wait(timeout=3)
        stopper.start()
        assert stopped.wait(timeout=3)
        assert not closed.wait(timeout=0.05)
        release.set()
        response = client.getresponse()
        response_body = response.read()
        assert response.status == 200 and response_groups(response_body)[0][2] == 0
        assert closed.wait(timeout=3)
        assert documents and all(not path.exists() for path in documents)
    finally:
        release.set()
        client.close()
        if stopper.ident is not None:
            stopper.join(timeout=3)
            assert not stopper.is_alive()
