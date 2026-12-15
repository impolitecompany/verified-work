// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;

import {Test} from "forge-std/Test.sol";
import {stdJson} from "forge-std/StdJson.sol";
import {WorkSettlement} from "../src/WorkSettlement.sol";
import {MockTIP20} from "./mocks/MockTIP20.sol";

/// @dev vectors.json (written by tools/gen_vectors.py with a wallet-style EIP-712 library) against the
///      contract: every digest, every signature, and a settlement built only from the file.
contract VectorsTest is Test {
    using stdJson for string;

    address internal constant TARGET = 0x00000000000000000000000000000000005e771E;
    address internal constant TOKEN = 0x20c0000000000000000000006a37DA5C996874BE;

    string internal json;
    WorkSettlement internal ws = WorkSettlement(TARGET);

    function setUp() public {
        json = vm.readFile("vectors.json");
        vm.warp(1_999_999_000);
        // A proxy at the vector's verifyingContract address, and a mock token at the vector's token address.
        WorkSettlement impl = new WorkSettlement();
        deployCodeTo(
            "ERC1967Proxy.sol:ERC1967Proxy",
            abi.encode(
                address(impl), abi.encodeCall(WorkSettlement.initialize, (address(this), address(0x7EA5), 200, 3600))
            ),
            TARGET
        );
        vm.etch(TOKEN, address(new MockTIP20()).code);
        ws.setTokenAllowed(TOKEN, true);
        ws.setTrustedProvider(json.readAddress(".accounts.trusted"), true);
    }

    function _recover(bytes32 digest, bytes memory sig) internal pure returns (address) {
        bytes32 r;
        bytes32 s;
        uint8 v;
        assembly {
            r := mload(add(sig, 0x20))
            s := mload(add(sig, 0x40))
            v := byte(0, mload(add(sig, 0x60)))
        }
        return ecrecover(digest, v, r, s);
    }

    function _check(string memory key, bytes32 contractDigest) internal view {
        assertEq(contractDigest, json.readBytes32(string.concat(key, ".digest")), key);
        assertEq(
            _recover(contractDigest, json.readBytes(string.concat(key, ".signature"))),
            json.readAddress(string.concat(key, ".signer")),
            key
        );
    }

    function _auth() internal view returns (WorkSettlement.JobAuthorization memory a) {
        string memory m = ".authorization.typedData.message";
        a.caller = json.readAddress(string.concat(m, ".caller"));
        a.nonce = json.readUint(string.concat(m, ".nonce"));
        a.token = json.readAddress(string.concat(m, ".token"));
        a.providerA = json.readAddress(string.concat(m, ".providerA"));
        a.providerB = json.readAddress(string.concat(m, ".providerB"));
        a.trustedProvider = json.readAddress(string.concat(m, ".trustedProvider"));
        a.taskClass = json.readBytes32(string.concat(m, ".taskClass"));
        a.specHash = json.readBytes32(string.concat(m, ".specHash"));
        a.maxPriceA = json.readUint(string.concat(m, ".maxPriceA"));
        a.maxPriceB = json.readUint(string.concat(m, ".maxPriceB"));
        a.maxPriceTrusted = json.readUint(string.concat(m, ".maxPriceTrusted"));
        a.maxFeeBps = json.readUint(string.concat(m, ".maxFeeBps"));
        a.budget = json.readUint(string.concat(m, ".budget"));
        a.revealDeadline = json.readUint(string.concat(m, ".revealDeadline"));
        a.expiry = json.readUint(string.concat(m, ".expiry"));
    }

    function test_Vectors_DigestsAndSignatures() public view {
        assertEq(block.chainid, json.readUint(".chainId"));
        assertEq(ws.domainSeparator(), json.readBytes32(".domainSeparator"));
        WorkSettlement.JobAuthorization memory a = _auth();
        bytes32 jobKey = json.readBytes32(".jobKey");
        assertEq(ws.hashJobAuthorization(a), jobKey);
        bytes32 cA = json.readBytes32(".commitmentA");
        bytes32 cB = json.readBytes32(".commitmentB");
        assertEq(ws.commitmentOf(jobKey, a.providerA, json.readBytes32(".answerHashA"), json.readBytes32(".saltA")), cA);
        assertEq(ws.commitmentOf(jobKey, a.providerB, json.readBytes32(".answerHashB"), json.readBytes32(".saltB")), cB);
        uint256 priceA = json.readUint(".priceA");
        uint256 priceB = json.readUint(".priceB");
        _check(".authorization", ws.authorizationDigest(a));
        _check(".commitA", ws.commitDigest(jobKey, a.providerA, priceA, cA));
        _check(".commitB", ws.commitDigest(jobKey, a.providerB, priceB, cB));
        _check(
            ".revealA",
            ws.revealDigest(
                jobKey, a.providerA, priceA, json.readBytes32(".answerHashA"), json.readBytes32(".saltA"), cB
            )
        );
        _check(
            ".revealB",
            ws.revealDigest(
                jobKey, a.providerB, priceB, json.readBytes32(".answerHashB"), json.readBytes32(".saltB"), cA
            )
        );
        _check(
            ".trustedAnswer",
            ws.trustedDigest(jobKey, json.readUint(".priceTrusted"), cA, cB, json.readBytes32(".answerHashTrusted"))
        );
    }

    function test_Vectors_SettlementBuiltFromTheFile() public {
        WorkSettlement.Settlement memory s;
        s.auth = _auth();
        s.priceA = json.readUint(".priceA");
        s.answerHashA = json.readBytes32(".answerHashA");
        s.saltA = json.readBytes32(".saltA");
        s.priceB = json.readUint(".priceB");
        s.answerHashB = json.readBytes32(".answerHashB");
        s.saltB = json.readBytes32(".saltB");
        s.priceTrusted = json.readUint(".priceTrusted");
        s.trustedHash = json.readBytes32(".answerHashTrusted");
        s.callerSig = json.readBytes(".authorization.signature");
        s.sigA = json.readBytes(".revealA.signature");
        s.sigB = json.readBytes(".revealB.signature");
        s.trustedSig = json.readBytes(".trustedAnswer.signature");

        MockTIP20(TOKEN).mint(s.auth.caller, 1_000_000);
        vm.startPrank(s.auth.caller);
        MockTIP20(TOKEN).approve(TARGET, 1_000_000);
        ws.deposit(TOKEN, 1_000_000);
        vm.stopPrank();

        ws.settle(s);
        assertEq(ws.creditOf(TOKEN, s.auth.providerA), json.readUint(".expected.paidA"));
        assertEq(ws.creditOf(TOKEN, s.auth.providerB), json.readUint(".expected.paidB"));
        assertEq(ws.creditOf(TOKEN, s.auth.trustedProvider), json.readUint(".expected.paidTrusted"));
        assertEq(ws.creditOf(TOKEN, address(0x7EA5)), json.readUint(".expected.fee"));
        assertEq(ws.creditOf(TOKEN, s.auth.caller), 1_000_000 - json.readUint(".expected.callerCharged"));

        // The same job with A's reveal replaced by its commit (A "did not reveal") is a replay now.
        vm.expectRevert();
        ws.settle(s);
    }

    function test_Vectors_CommitSignatureSettlesAMissingReveal() public {
        WorkSettlement.Settlement memory s;
        s.auth = _auth();
        // B did not reveal: its signed commit stands in; A's reveal names B's commitment.
        s.priceA = json.readUint(".priceA");
        s.answerHashA = json.readBytes32(".answerHashA");
        s.saltA = json.readBytes32(".saltA");
        s.priceB = json.readUint(".priceB");
        s.commitmentB = json.readBytes32(".commitmentB");
        s.priceTrusted = json.readUint(".priceTrusted");
        s.trustedHash = json.readBytes32(".answerHashTrusted");
        s.callerSig = json.readBytes(".authorization.signature");
        s.sigA = json.readBytes(".revealA.signature");
        s.sigB = json.readBytes(".commitB.signature");
        s.trustedSig = json.readBytes(".trustedAnswer.signature");
        MockTIP20(TOKEN).mint(s.auth.caller, 1_000_000);
        vm.startPrank(s.auth.caller);
        MockTIP20(TOKEN).approve(TARGET, 1_000_000);
        ws.deposit(TOKEN, 1_000_000);
        vm.stopPrank();
        vm.warp(s.auth.revealDeadline);
        ws.settle(s);
        assertEq(ws.creditOf(TOKEN, s.auth.providerA), json.readUint(".expected.paidA"));
        assertEq(ws.creditOf(TOKEN, s.auth.trustedProvider), json.readUint(".expected.paidTrusted"));
    }
}
