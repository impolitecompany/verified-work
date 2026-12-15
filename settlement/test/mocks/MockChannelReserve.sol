// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;

import {ITIP20ChannelReserve} from "../../src/interfaces/ITIP20ChannelReserve.sol";
import {MockTIP20} from "./MockTIP20.sol";

/**
 * @title MockChannelReserve
 * @dev Test stand-in for Tempo's TIP20ChannelReserve precompile (TIP-1034), written from the precompile's
 *      Rust source (tempoxyz/tempo, crates/precompiles/src/tip20_channel_reserve/mod.rs, T12 and later
 *      ordering) and checked against the live node; see test/ReserveParity.t.sol for each comparison.
 *      Tests `vm.etch` this code at the precompile address, so `address(this)` is that address and the
 *      channel ids, the domain separator and the voucher digests equal the real ones for the chain id.
 *
 *      Known differences from the precompile:
 *        - `expiringNonceHash` comes from a counter here; the precompile derives it from the enclosing
 *          transaction, and it is only learnt from the ChannelOpened event in both cases;
 *        - vouchers are checked with ecrecover on a 65-byte signature only; the precompile accepts every
 *          Tempo signature type;
 *        - no storage credits, no TIP-403 / TIP-1028 policy checks beyond what MockTIP20 does itself,
 *          no TIP-1166 configuration commitments, no same-transaction reopen guard;
 *        - tokens move through MockTIP20.systemTransfer (no allowance), as the precompile moves them
 *          natively.
 */
contract MockChannelReserve is ITIP20ChannelReserve {
    bytes32 public constant VOUCHER_TYPEHASH = keccak256("Voucher(bytes32 channelId,uint96 cumulativeAmount)");
    uint64 public constant CLOSE_GRACE_PERIOD = 15 minutes;

    bytes32 private constant _DOMAIN_TYPEHASH =
        keccak256("EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)");

    mapping(bytes32 => ChannelState) private _channels;
    uint256 private _openCounter;

    function open(
        address payee,
        address operator,
        address token,
        uint96 deposit,
        bytes32 salt,
        address authorizedSigner
    ) external returns (bytes32 channelId) {
        if (payee == address(0) || bytes12(bytes20(payee)) == bytes12(0x20c000000000000000000000)) {
            revert InvalidPayee();
        }
        if (token == address(0)) revert InvalidToken();
        if (deposit == 0) revert ZeroDeposit();
        bytes32 expiringNonceHash = keccak256(abi.encode(block.chainid, msg.sender, ++_openCounter));
        channelId = computeChannelId(msg.sender, payee, operator, token, salt, authorizedSigner, expiringNonceHash);
        if (_channels[channelId].deposit != 0) revert ChannelAlreadyExists();
        MockTIP20(token).systemTransfer(msg.sender, address(this), deposit);
        _channels[channelId] = ChannelState({settled: 0, deposit: deposit, closeRequestedAt: 0});
        emit ChannelOpened(
            channelId, msg.sender, payee, operator, token, authorizedSigner, salt, expiringNonceHash, deposit
        );
    }

    function settle(ChannelDescriptor calldata d, uint96 cumulativeAmount, bytes calldata signature) external {
        bytes32 channelId = _id(d);
        ChannelState memory st = _load(channelId);
        _onlyPayeeOrOperator(d);
        if (cumulativeAmount > st.deposit) revert AmountExceedsDeposit();
        if (cumulativeAmount <= st.settled) revert AmountNotIncreasing();
        _checkVoucher(d, channelId, cumulativeAmount, signature);
        uint96 delta = cumulativeAmount - st.settled;
        MockTIP20(d.token).systemTransfer(address(this), d.payee, delta);
        _channels[channelId].settled = cumulativeAmount;
        emit Settled(channelId, d.payer, d.payee, cumulativeAmount, delta, cumulativeAmount);
    }

    function topUp(ChannelDescriptor calldata d, uint96 additionalDeposit) external {
        bytes32 channelId = _id(d);
        ChannelState memory st = _load(channelId);
        if (msg.sender != d.payer) revert NotPayer();
        if (additionalDeposit > type(uint96).max - st.deposit) revert DepositOverflow();
        if (additionalDeposit > 0) {
            st.deposit += additionalDeposit;
            MockTIP20(d.token).systemTransfer(msg.sender, address(this), additionalDeposit);
        }
        if (st.closeRequestedAt != 0) {
            st.closeRequestedAt = 0;
            emit CloseRequestCancelled(channelId, d.payer, d.payee);
        }
        _channels[channelId] = st;
        emit TopUp(channelId, d.payer, d.payee, additionalDeposit, st.deposit);
    }

    function requestClose(ChannelDescriptor calldata d) external {
        bytes32 channelId = _id(d);
        ChannelState memory st = _load(channelId);
        if (msg.sender != d.payer) revert NotPayer();
        if (st.closeRequestedAt == 0) {
            _channels[channelId].closeRequestedAt = uint32(block.timestamp);
            emit CloseRequested(channelId, d.payer, d.payee, block.timestamp + CLOSE_GRACE_PERIOD);
        }
    }

    function close(
        ChannelDescriptor calldata d,
        uint96 cumulativeAmount,
        uint96 captureAmount,
        bytes calldata signature
    ) external {
        bytes32 channelId = _id(d);
        ChannelState memory st = _load(channelId);
        _onlyPayeeOrOperator(d);
        if (captureAmount < st.settled || captureAmount > cumulativeAmount) revert CaptureAmountInvalid();
        if (captureAmount > st.deposit) revert AmountExceedsDeposit();
        if (captureAmount > st.settled) _checkVoucher(d, channelId, cumulativeAmount, signature);
        uint96 delta = captureAmount - st.settled;
        uint96 refund = st.deposit - captureAmount;
        if (delta != 0) MockTIP20(d.token).systemTransfer(address(this), d.payee, delta);
        if (refund != 0) MockTIP20(d.token).systemTransfer(address(this), d.payer, refund);
        delete _channels[channelId];
        emit ChannelClosed(channelId, d.payer, d.payee, captureAmount, refund);
    }

    function withdraw(ChannelDescriptor calldata d) external {
        bytes32 channelId = _id(d);
        ChannelState memory st = _load(channelId);
        if (msg.sender != d.payer) revert NotPayer();
        if (st.closeRequestedAt == 0 || block.timestamp < uint256(st.closeRequestedAt) + CLOSE_GRACE_PERIOD) {
            revert CloseNotReady();
        }
        uint96 refund = st.deposit - st.settled;
        if (refund != 0) MockTIP20(d.token).systemTransfer(address(this), d.payer, refund);
        delete _channels[channelId];
        emit ChannelClosed(channelId, d.payer, d.payee, st.settled, refund);
    }

    function getChannel(ChannelDescriptor calldata d) external view returns (Channel memory channel) {
        channel.descriptor = d;
        channel.state = _channels[_id(d)];
    }

    function getChannelState(bytes32 channelId) external view returns (ChannelState memory) {
        return _channels[channelId];
    }

    function getChannelStatesBatch(bytes32[] calldata channelIds) external view returns (ChannelState[] memory states) {
        states = new ChannelState[](channelIds.length);
        for (uint256 i; i < channelIds.length; ++i) {
            states[i] = _channels[channelIds[i]];
        }
    }

    function computeChannelId(
        address payer,
        address payee,
        address operator,
        address token,
        bytes32 salt,
        address authorizedSigner,
        bytes32 expiringNonceHash
    ) public view returns (bytes32) {
        return keccak256(
            abi.encode(
                payer, payee, operator, token, salt, authorizedSigner, expiringNonceHash, address(this), block.chainid
            )
        );
    }

    function getVoucherDigest(bytes32 channelId, uint96 cumulativeAmount) public view returns (bytes32) {
        return keccak256(
            abi.encodePacked(
                "\x19\x01", domainSeparator(), keccak256(abi.encode(VOUCHER_TYPEHASH, channelId, cumulativeAmount))
            )
        );
    }

    function verifyVoucher(ChannelDescriptor calldata d, uint96 cumulativeAmount, bytes calldata signature)
        external
        view
        returns (bool)
    {
        bytes32 channelId = _id(d);
        _load(channelId);
        return _validVoucher(d, channelId, cumulativeAmount, signature);
    }

    function domainSeparator() public view returns (bytes32) {
        return keccak256(
            abi.encode(
                _DOMAIN_TYPEHASH, keccak256("TIP20 Channel Reserve"), keccak256("1"), block.chainid, address(this)
            )
        );
    }

    function _id(ChannelDescriptor calldata d) private view returns (bytes32) {
        return computeChannelId(d.payer, d.payee, d.operator, d.token, d.salt, d.authorizedSigner, d.expiringNonceHash);
    }

    function _load(bytes32 channelId) private view returns (ChannelState memory st) {
        st = _channels[channelId];
        if (st.deposit == 0) revert ChannelNotFound();
    }

    function _onlyPayeeOrOperator(ChannelDescriptor calldata d) private view {
        if (msg.sender != d.payee && (d.operator == address(0) || msg.sender != d.operator)) {
            revert NotPayeeOrOperator();
        }
    }

    function _checkVoucher(ChannelDescriptor calldata d, bytes32 channelId, uint96 amount, bytes calldata signature)
        private
        view
    {
        if (!_validVoucher(d, channelId, amount, signature)) revert InvalidSignature();
    }

    function _validVoucher(ChannelDescriptor calldata d, bytes32 channelId, uint96 amount, bytes calldata signature)
        private
        view
        returns (bool)
    {
        if (signature.length != 65) return false;
        address expected = d.authorizedSigner != address(0) ? d.authorizedSigner : d.payer;
        bytes32 r = bytes32(signature[0:32]);
        bytes32 s = bytes32(signature[32:64]);
        uint8 v = uint8(signature[64]);
        address recovered = ecrecover(getVoucherDigest(channelId, amount), v, r, s);
        return recovered != address(0) && recovered == expected;
    }
}
