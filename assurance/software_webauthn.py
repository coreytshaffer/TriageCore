"""Software-signed WebAuthn fixtures for offline verification tests."""

import hashlib
import json
import struct

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

from triage_core.authz import (
    AuthorizationRequest,
    AuthzHardwareUnavailable,
    EnrolledCredential,
    HumanAuthorizationReceipt,
    b64url_encode,
    compute_challenge,
)


def build_software_receipt(
    request: AuthorizationRequest, *, up: bool, uv: bool,
    rp_for_hash: str | None, origin: str, tamper_auth: bool, tamper_sig: bool,
    wrong_key: bool, human_id: str, credential_id: bytes, recorded_at: str,
) -> tuple[HumanAuthorizationReceipt, EnrolledCredential]:
    """Sign the canonical challenge using a fresh, synthetic ES256 credential."""
    try:
        from fido2 import cbor
        from fido2.cose import ES256
        from fido2.webauthn import (
            AuthenticationResponse,
            AuthenticatorAssertionResponse,
            AuthenticatorData,
            CollectedClientData,
        )
    except ImportError as exc:
        raise AuthzHardwareUnavailable("python-fido2 unavailable") from exc

    private_key = ec.generate_private_key(ec.SECP256R1())
    cose_public = ES256.from_cryptography_key(private_key.public_key())
    enrolled = EnrolledCredential(
        human_id=human_id,
        label="synthetic software credential",
        credential_id=b64url_encode(credential_id),
        public_key_cose=b64url_encode(cbor.encode(cose_public)),
    )

    client_data = CollectedClientData.create(
        type="webauthn.get", challenge=compute_challenge(request), origin=origin
    )
    rp_hash = hashlib.sha256((rp_for_hash or request.rp_id).encode()).digest()
    flags = (0x01 if up else 0) | (0x04 if uv else 0)
    auth_data = AuthenticatorData(rp_hash + bytes([flags]) + struct.pack(">I", 0))
    signing_key = ec.generate_private_key(ec.SECP256R1()) if wrong_key else private_key
    signature = signing_key.sign(
        bytes(auth_data) + client_data.hash, ec.ECDSA(hashes.SHA256())
    )
    if tamper_sig:
        signature = signature[:-1] + bytes([signature[-1] ^ 0x01])

    wire = dict(
        AuthenticationResponse(
            raw_id=credential_id,
            response=AuthenticatorAssertionResponse(
                client_data=client_data, authenticator_data=auth_data, signature=signature,
            ),
        )
    )
    if tamper_auth:
        tampered = bytearray(bytes(auth_data))
        tampered[0] ^= 0x01
        wire["response"]["authenticatorData"] = b64url_encode(bytes(tampered))
    receipt = HumanAuthorizationReceipt(
        request=request, credential_id=b64url_encode(credential_id),
        assertion_response=json.loads(json.dumps(wire)), user_verified=uv,
        recorded_at=recorded_at,
    )
    return receipt, enrolled
