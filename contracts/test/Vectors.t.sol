// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;

import {Test} from "forge-std/Test.sol";
import {Vm} from "forge-std/Vm.sol";
import {stdJson} from "forge-std/StdJson.sol";
import {WorkSettlement} from "../src/WorkSettlement.sol";
import {MockTIP20} from "./mocks/MockTIP20.sol";

/// @dev vectors.json (written by tools/gen_vectors.py with a wallet-style EIP-712 library) against the
///      contract: every type hash, digest and signature of each job in the file, and each job settled
///      from the file alone with the outcome, flags and amounts the file expects.
contract VectorsTest is Test {
    using stdJson for string;

    address internal constant TARGET = 0x00000000000000000000000000000000005e771E;
    address internal constant TOKEN = 0x20c0000000000000000000006a37DA5C996874BE;
    address internal constant TREASURY = address(0x7EA5);
    uint256 internal constant FUNDING = 1_000_000;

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
                address(impl),
                abi.encodeCall(WorkSettlement.initialize, (address(this), TREASURY, json.readUint(".feeBps"), 3600))
            ),
            TARGET
        );
        vm.etch(TOKEN, address(new MockTIP20()).code);
        ws.setTokenAllowed(TOKEN, true);
        ws.setTrustedProvider(json.readAddress(".accounts.trusted"), true);
        ws.setMidProvider(json.readAddress(".accounts.mid"), true);
        address caller = json.readAddress(".accounts.caller");
        MockTIP20(TOKEN).mint(caller, FUNDING);
        vm.startPrank(caller);
        MockTIP20(TOKEN).approve(TARGET, FUNDING);
        ws.deposit(TOKEN, FUNDING);
        vm.stopPrank();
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

    function _key(string memory job, string memory field) internal pure returns (string memory) {
        return string.concat(".jobs.", job, ".", field);
    }

    function _check(string memory job, string memory message, bytes32 contractDigest, address signer) internal view {
        string memory key = _key(job, message);
        assertEq(contractDigest, json.readBytes32(string.concat(key, ".digest")), key);
        assertEq(json.readAddress(string.concat(key, ".signer")), signer, key);
        assertEq(_recover(contractDigest, json.readBytes(string.concat(key, ".signature"))), signer, key);
    }

    function _auth(string memory job) internal view returns (WorkSettlement.JobAuthorization memory a) {
        string memory m = _key(job, "authorization.typedData.message.");
        a.caller = json.readAddress(string.concat(m, "caller"));
        a.nonce = json.readUint(string.concat(m, "nonce"));
        a.token = json.readAddress(string.concat(m, "token"));
        a.providerA = json.readAddress(string.concat(m, "providerA"));
        a.providerB = json.readAddress(string.concat(m, "providerB"));
        a.midProvider = json.readAddress(string.concat(m, "midProvider"));
        a.trustedProvider = json.readAddress(string.concat(m, "trustedProvider"));
        a.taskClass = json.readBytes32(string.concat(m, "taskClass"));
        a.specHash = json.readBytes32(string.concat(m, "specHash"));
        a.maxPriceA = json.readUint(string.concat(m, "maxPriceA"));
        a.maxPriceB = json.readUint(string.concat(m, "maxPriceB"));
        a.maxPriceMid = json.readUint(string.concat(m, "maxPriceMid"));
        a.maxPriceTrusted = json.readUint(string.concat(m, "maxPriceTrusted"));
        a.maxFeeBps = json.readUint(string.concat(m, "maxFeeBps"));
        a.maxFlatFee = json.readUint(string.concat(m, "maxFlatFee"));
        a.budget = json.readUint(string.concat(m, "budget"));
        a.revealDeadline = json.readUint(string.concat(m, "revealDeadline"));
        a.expiry = json.readUint(string.concat(m, "expiry"));
    }

    /// @dev The settlement of a job with both reveals and every answer the file has for it.
    function _settlement(string memory job) internal view returns (WorkSettlement.Settlement memory s) {
        s.auth = _auth(job);
        s.priceA = json.readUint(_key(job, "priceA"));
        s.answerHashA = json.readBytes32(_key(job, "answerHashA"));
        s.saltA = json.readBytes32(_key(job, "saltA"));
        s.priceB = json.readUint(_key(job, "priceB"));
        s.answerHashB = json.readBytes32(_key(job, "answerHashB"));
        s.saltB = json.readBytes32(_key(job, "saltB"));
        s.callerSig = json.readBytes(_key(job, "authorization.signature"));
        s.sigA = json.readBytes(_key(job, "revealA.signature"));
        s.sigB = json.readBytes(_key(job, "revealB.signature"));
        if (json.readBool(_key(job, "hasMidAnswer"))) {
            s.priceMid = json.readUint(_key(job, "priceMid"));
            s.midHash = json.readBytes32(_key(job, "answerHashMid"));
            s.midSig = json.readBytes(_key(job, "midAnswer.signature"));
        }
        if (json.readBool(_key(job, "hasTrustedAnswer"))) {
            s.priceTrusted = json.readUint(_key(job, "priceTrusted"));
            s.trustedHash = json.readBytes32(_key(job, "answerHashTrusted"));
            s.trustedSig = json.readBytes(_key(job, "trustedAnswer.signature"));
        }
    }

    function test_Vectors_DomainAndTypeHashes() public view {
        assertEq(block.chainid, json.readUint(".chainId"));
        assertEq(ws.domainSeparator(), json.readBytes32(".domainSeparator"));
        assertEq(ws.JOB_AUTHORIZATION_TYPEHASH(), json.readBytes32(".typeHashes.JobAuthorization"));
        assertEq(ws.PROVIDER_COMMIT_TYPEHASH(), json.readBytes32(".typeHashes.ProviderCommit"));
        assertEq(ws.PROVIDER_REVEAL_TYPEHASH(), json.readBytes32(".typeHashes.ProviderReveal"));
        assertEq(ws.MID_ANSWER_TYPEHASH(), json.readBytes32(".typeHashes.MidAnswer"));
        assertEq(ws.TRUSTED_ANSWER_TYPEHASH(), json.readBytes32(".typeHashes.TrustedAnswer"));
    }

    function test_Vectors_DigestsAndSignatures() public view {
        string[] memory names = json.readStringArray(".jobNames");
        assertEq(names.length, 4);
        for (uint256 i; i < names.length; ++i) {
            string memory job = names[i];
            WorkSettlement.Settlement memory s = _settlement(job);
            WorkSettlement.JobAuthorization memory a = s.auth;
            bytes32 jobKey = json.readBytes32(_key(job, "jobKey"));
            assertEq(ws.hashJobAuthorization(a), jobKey, job);
            bytes32 cA = json.readBytes32(_key(job, "commitmentA"));
            bytes32 cB = json.readBytes32(_key(job, "commitmentB"));
            assertEq(ws.commitmentOf(jobKey, a.providerA, s.answerHashA, s.saltA), cA, job);
            assertEq(ws.commitmentOf(jobKey, a.providerB, s.answerHashB, s.saltB), cB, job);
            _check(job, "authorization", ws.authorizationDigest(a), a.caller);
            _check(job, "commitA", ws.commitDigest(jobKey, a.providerA, s.priceA, cA), a.providerA);
            _check(job, "commitB", ws.commitDigest(jobKey, a.providerB, s.priceB, cB), a.providerB);
            _check(
                job, "revealA", ws.revealDigest(jobKey, a.providerA, s.priceA, s.answerHashA, s.saltA, cB), a.providerA
            );
            _check(
                job, "revealB", ws.revealDigest(jobKey, a.providerB, s.priceB, s.answerHashB, s.saltB, cA), a.providerB
            );
            if (s.midHash != bytes32(0)) {
                _check(job, "midAnswer", ws.midDigest(jobKey, s.priceMid, cA, cB, s.midHash), a.midProvider);
            }
            if (s.trustedHash != bytes32(0)) {
                _check(
                    job,
                    "trustedAnswer",
                    ws.trustedDigest(jobKey, s.priceTrusted, cA, cB, s.trustedHash),
                    a.trustedProvider
                );
            }
        }
        // The job without a middle rung names the zero address and a zero maximum price for it.
        assertEq(_auth("noMidProvider").midProvider, address(0));
        assertEq(_auth("noMidProvider").maxPriceMid, 0);
        assertEq(_auth("midDecided").midProvider, json.readAddress(".accounts.mid"));
    }

    /// @dev Each job settled from the file: the event's outcome, flags and amounts, and the credits.
    function test_Vectors_EachJobSettlesAsExpected() public {
        string[] memory names = json.readStringArray(".jobNames");
        for (uint256 i; i < names.length; ++i) {
            string memory job = names[i];
            WorkSettlement.Settlement memory s = _settlement(job);
            address[5] memory who = [
                s.auth.providerA, s.auth.providerB, json.readAddress(".accounts.mid"), s.auth.trustedProvider, TREASURY
            ];
            uint256[5] memory before;
            for (uint256 k; k < 5; ++k) {
                before[k] = ws.creditOf(TOKEN, who[k]);
            }
            uint256 callerBefore = ws.creditOf(TOKEN, s.auth.caller);

            // The flat fee is contract state: the file says what it is when the job is settled.
            ws.setFlatFee(json.readUint(_key(job, "contractFlatFee")));
            vm.recordLogs();
            ws.settle(s);
            (uint256 result, uint256 paidMid, uint256 flatFee) = _settledEvent();
            assertEq(flatFee, json.readUint(_key(job, "expected.flatFee")), job);
            (
                WorkSettlement.Outcome outcome,
                uint256 flags,
                uint256 paidA,
                uint256 paidB,
                uint256 paidTrusted,
                uint256 fee
            ) = ws.decodeResult(result);
            string memory e = _key(job, "expected.");
            assertEq(uint256(outcome), json.readUint(string.concat(e, "outcome")), job);
            assertEq(flags, json.readUint(string.concat(e, "flags")), job);
            uint256[5] memory paid = [paidA, paidB, paidMid, paidTrusted, fee];
            string[5] memory fields = ["paidA", "paidB", "paidMid", "paidTrusted", "fee"];
            uint256 total;
            for (uint256 k; k < 5; ++k) {
                assertEq(paid[k], json.readUint(string.concat(e, fields[k])), string.concat(job, " ", fields[k]));
                assertEq(ws.creditOf(TOKEN, who[k]) - before[k], paid[k], string.concat(job, " ", fields[k]));
                total += paid[k];
            }
            assertEq(total, json.readUint(string.concat(e, "callerCharged")), job);
            assertEq(callerBefore - ws.creditOf(TOKEN, s.auth.caller), total, job);

            // Settled once.
            vm.expectRevert(
                abi.encodeWithSelector(
                    WorkSettlement.SettlementRejected.selector,
                    json.readBytes32(_key(job, "jobKey")),
                    WorkSettlement.Reason.NonceUsed
                )
            );
            ws.settle(s);
        }
    }

    function _settledEvent() internal returns (uint256 result, uint256 paidMid, uint256 flatFee) {
        Vm.Log[] memory logs = vm.getRecordedLogs();
        (,,,,,,,, result, paidMid, flatFee) = abi.decode(
            logs[logs.length - 1].data,
            (address, address, address, address, address, bytes32, bytes32, bytes32, uint256, uint256, uint256)
        );
    }

    /// @dev B did not reveal: its signed commit stands in; A's reveal names B's commitment.
    function test_Vectors_CommitSignatureSettlesAMissingReveal() public {
        string[2] memory names = ["noMidProvider", "midDecided"];
        for (uint256 i; i < names.length; ++i) {
            string memory job = names[i];
            WorkSettlement.Settlement memory s = _settlement(job);
            s.answerHashB = bytes32(0);
            s.saltB = bytes32(0);
            s.commitmentB = json.readBytes32(_key(job, "commitmentB"));
            s.sigB = json.readBytes(_key(job, "commitB.signature"));
            vm.warp(s.auth.revealDeadline);
            ws.settle(s);
            assertEq(ws.creditOf(TOKEN, s.auth.providerA), (i + 1) * json.readUint(_key(job, "expected.paidA")));
            assertEq(ws.creditOf(TOKEN, s.auth.providerB), 0);
        }
        assertEq(
            ws.creditOf(TOKEN, json.readAddress(".accounts.mid")), json.readUint(".jobs.midDecided.expected.paidMid")
        );
        assertEq(
            ws.creditOf(TOKEN, json.readAddress(".accounts.trusted")),
            json.readUint(".jobs.noMidProvider.expected.paidTrusted")
        );
    }
}
