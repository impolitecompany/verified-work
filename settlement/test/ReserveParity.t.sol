// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;

import {ITIP20ChannelReserve} from "../src/interfaces/ITIP20ChannelReserve.sol";
import {SettlementTest} from "./utils/SettlementTest.sol";

/**
 * @dev Pins MockChannelReserve to the real TIP20ChannelReserve precompile.
 *
 *      Every constant below was read from Tempo's own nodes (tempo/v1.19.4, mainnet 4217 and testnet
 *      42431, 2026-12-15) with `cast call` or with tools/tempo_sim.py (eth_simulateV1; results in
 *      gas/tempo-<chainId>.json). The comparisons:
 *
 *      | # | Behaviour                                                   | Real precompile (node)                 | Mock, tested here                      |
 *      |---|-------------------------------------------------------------|----------------------------------------|----------------------------------------|
 *      | 1 | CLOSE_GRACE_PERIOD, VOUCHER_TYPEHASH                        | 900, 0x4730b4b2...                     | test_Parity_Constants                  |
 *      | 2 | domainSeparator per chain id                                | 0x6465ffa0... / 0xa3aa4750...          | test_Parity_DomainSeparator            |
 *      | 3 | computeChannelId for fixed inputs                           | 0x600aba61... / 0xdb9a34ac...          | test_Parity_ChannelId                  |
 *      | 4 | getVoucherDigest for fixed inputs                           | 0xf027a444... / 0x862f99bf...          | test_Parity_VoucherDigest              |
 *      | 5 | open needs no token approval; id only known from the event  | simulated open, no approve             | test_Parity_OpenNeedsNoApproval        |
 *      | 6 | settle by the payee contract pays payee the delta           | pull succeeded, credits == balance     | test_Parity_SettlePaysDelta            |
 *      | 7 | settle by a stranger                                        | NotPayeeOrOperator 0x626a2a3d          | test_Parity_ErrorSelectors + main suite|
 *      | 8 | same voucher twice                                          | AmountNotIncreasing 0x32d2c1a3         | test_Parity_ErrorSelectors + main suite|
 *      | 9 | voucher above the deposit                                   | AmountExceedsDeposit 0xbd0d7138        | test_Parity_ErrorSelectors + main suite|
 *      | 10| voucher signed by another key                               | InvalidSignature 0x8baa579f            | test_Parity_ErrorSelectors + main suite|
 *      | 11| close by the payee, capture == settled, no signature        | refund of deposit - settled to payer   | test_Parity_CloseRefunds               |
 *      | 12| requestClose, withdraw before 900 s                         | CloseNotReady 0x02b81e29 at +898 s     | test_Parity_UnilateralClose            |
 *      | 13| settle during the grace period; withdraw at +900 s          | both succeed; refund deposit - settled | test_Parity_UnilateralClose            |
 *      | 14| unknown channel                                             | ChannelNotFound 0x1e07dd94             | test_Parity_ErrorSelectors + main suite|
 *
 *      Not compared (the mock does not model them): storage credits (a re-open after a close costs the
 *      payer about 56k gas instead of about 295k), TIP-403 / TIP-1028 policy checks, TIP-1166 signer
 *      configuration commitments, non-secp256k1 voucher signatures, the same-transaction reopen guard.
 */
contract ReserveParityTest is SettlementTest {
    function test_Parity_Constants() public view {
        assertEq(reserve.CLOSE_GRACE_PERIOD(), 900);
        assertEq(reserve.VOUCHER_TYPEHASH(), 0x4730b4b2fe8de522475e80e010877c5b58ad10eb07fd0436615ee123f743bbe8);
    }

    function test_Parity_DomainSeparator() public {
        vm.chainId(4217);
        assertEq(reserve.domainSeparator(), 0x6465ffa0b0c1e7cfc1a894ba54d79615bc06fd7cc9cfec558f3df82189d17367);
        vm.chainId(42431);
        assertEq(reserve.domainSeparator(), 0xa3aa475070603a80823360e5a4a0d3b4fe2cd4e82a109ee3c21a4640a199688d);
    }

    function _id() internal view returns (bytes32) {
        return reserve.computeChannelId(
            address(0xA1),
            address(0xB2),
            address(0),
            0x20c0000000000000000000006a37DA5C996874BE,
            bytes32(uint256(7)),
            address(0xC3),
            bytes32(uint256(0xee))
        );
    }

    function test_Parity_ChannelId() public {
        vm.chainId(4217);
        assertEq(_id(), 0x600aba61c92d12ba1e1930a626bbffd0be908aba040d2cb58deafb120f68edde);
        vm.chainId(42431);
        assertEq(_id(), 0xdb9a34ac575948e30563542fdc6b14e93ade2489e66a61f9655439f70aa09373);
    }

    function test_Parity_VoucherDigest() public {
        bytes32 id = 0x1111111111111111111111111111111111111111111111111111111111111111;
        vm.chainId(4217);
        assertEq(
            reserve.getVoucherDigest(id, 123456789), 0xf027a44406c9e22f35c70bd1ed07767a63d96c6e754510fcd06194eed9ff0c37
        );
        vm.chainId(42431);
        assertEq(
            reserve.getVoucherDigest(id, 123456789), 0x862f99bf26113f607808516791a834b00d275233c0202a269144f092110f8574
        );
    }

    function test_Parity_ErrorSelectors() public pure {
        assertEq(ITIP20ChannelReserve.NotPayeeOrOperator.selector, bytes4(0x626a2a3d));
        assertEq(ITIP20ChannelReserve.AmountNotIncreasing.selector, bytes4(0x32d2c1a3));
        assertEq(ITIP20ChannelReserve.AmountExceedsDeposit.selector, bytes4(0xbd0d7138));
        assertEq(ITIP20ChannelReserve.InvalidSignature.selector, bytes4(0x8baa579f));
        assertEq(ITIP20ChannelReserve.CloseNotReady.selector, bytes4(0x02b81e29));
        assertEq(ITIP20ChannelReserve.ChannelNotFound.selector, bytes4(0x1e07dd94));
    }

    function test_Parity_OpenNeedsNoApproval() public {
        ITIP20ChannelReserve.ChannelDescriptor memory d = _open(0xBEEF, 1000, address(0));
        assertEq(token.allowance(d.payer, RESERVE_ADDR), 0);
        assertEq(token.balanceOf(RESERVE_ADDR), FUNDING - FUNDING + 1000);
        assertTrue(d.expiringNonceHash != bytes32(0));
        ITIP20ChannelReserve.Channel memory ch = reserve.getChannel(d);
        assertEq(ch.state.deposit, 1000);
        assertEq(ch.state.settled, 0);
        assertEq(ch.state.closeRequestedAt, 0);
    }

    function test_Parity_SettlePaysDelta() public {
        ITIP20ChannelReserve.ChannelDescriptor memory d = _open(0xBEEF, 1000, address(0));
        uint256 beforeBalance = token.balanceOf(address(ws));
        ws.pull(d, 300, _voucher(0xBEEF, d, 300));
        ws.pull(d, 800, _voucher(0xBEEF, d, 800));
        assertEq(token.balanceOf(address(ws)) - beforeBalance, 800);
        assertEq(reserve.getChannel(d).state.settled, 800);
        assertTrue(reserve.verifyVoucher(d, 900, _voucher(0xBEEF, d, 900)));
        assertFalse(reserve.verifyVoucher(d, 900, _voucher(0xBEEF, d, 901)));
    }

    function test_Parity_CloseRefunds() public {
        address payer = vm.addr(0xBEEF);
        ITIP20ChannelReserve.ChannelDescriptor memory d = _open(0xBEEF, 1000, address(0));
        ws.pull(d, 300, _voucher(0xBEEF, d, 300));
        vm.prank(payer);
        ws.closeChannel(d, 300, 300, "");
        assertEq(token.balanceOf(payer), 700);
        assertEq(reserve.getChannel(d).state.deposit, 0);
    }

    function test_Parity_UnilateralClose() public {
        address payer = vm.addr(0xBEEF);
        ITIP20ChannelReserve.ChannelDescriptor memory d = _open(0xBEEF, 1000, address(0));
        bytes memory v = _voucher(0xBEEF, d, 300);
        uint256 t0 = block.timestamp;
        vm.prank(payer);
        reserve.requestClose(d);
        vm.warp(t0 + 898);
        vm.expectRevert(ITIP20ChannelReserve.CloseNotReady.selector);
        vm.prank(payer);
        reserve.withdraw(d);
        vm.warp(t0 + 899);
        ws.pull(d, 300, v);
        vm.warp(t0 + 900);
        vm.prank(payer);
        reserve.withdraw(d);
        assertEq(token.balanceOf(payer), 700);
        vm.expectRevert(ITIP20ChannelReserve.ChannelNotFound.selector);
        ws.pull(d, 400, v);
    }
}
