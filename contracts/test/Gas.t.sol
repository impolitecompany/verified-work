// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;

import {Vm} from "forge-std/Vm.sol";
import {AgreementEvaluator} from "../src/AgreementEvaluator.sol";
import {Fixture} from "./AgreementEvaluator.t.sol";

/// @dev Execution gas of the four lifecycle calls, each measured as a fresh transaction would see it
///      (all touched accounts and storage slots cold; the 21000 intrinsic gas and calldata are not included).
///      Run `make gas` to print the numbers; VERIFICATION.md records them.
contract GasTest is Fixture {
    function _cool() internal {
        vm.cool(address(ae));
        vm.cool(address(escrow));
        vm.cool(address(usdc));
        vm.cool(seat);
    }

    function test_Gas_Lifecycle() public {
        uint256 jobId = _create();
        usdc.mint(caller, BUDGET);
        AgreementEvaluator.OpenParams memory p = _params(BUDGET);
        bytes32 cA = ae.commitmentOf(jobId, provA, HASH_X, SALT_A);
        bytes32 cB = ae.commitmentOf(jobId, provB, HASH_X, SALT_B);

        _cool();
        vm.prank(caller);
        uint256 g = gasleft();
        ae.openJob(jobId, p);
        emit log_named_uint("openJob", g - gasleft());

        vm.startPrank(caller);
        usdc.approve(address(escrow), BUDGET);
        escrow.fund(jobId, address(usdc), BUDGET, "");
        vm.stopPrank();

        _cool();
        vm.prank(provA);
        g = gasleft();
        ae.commit(jobId, cA);
        emit log_named_uint("commit (first)", g - gasleft());

        _cool();
        vm.prank(provB);
        g = gasleft();
        ae.commit(jobId, cB);
        emit log_named_uint("commit (second)", g - gasleft());

        _cool();
        vm.prank(provA);
        g = gasleft();
        ae.reveal(jobId, HASH_X, SALT_A);
        emit log_named_uint("reveal (first)", g - gasleft());

        _cool();
        vm.prank(provB);
        g = gasleft();
        ae.reveal(jobId, HASH_X, SALT_B);
        emit log_named_uint("reveal (second)", g - gasleft());

        _cool();
        g = gasleft();
        ae.finalize(jobId);
        emit log_named_uint("finalize (Passed, two payments)", g - gasleft());
    }

    /// @dev Storage writes per call, split by contract: slots taken from zero to non-zero (the expensive
    ///      kind, and the one chains with storage-creation pricing charge most for), other writes that change
    ///      a value, and slots cleared. Transient storage is not counted. Run with `make gas`.
    function test_Gas_StorageWrites() public {
        usdc.mint(caller, BUDGET);
        AgreementEvaluator.OpenParams memory p = _params(BUDGET);

        vm.startStateDiffRecording();
        uint256 jobId = _create();
        _report("createJob (escrow call by the client)");

        vm.startStateDiffRecording();
        vm.prank(caller);
        ae.openJob(jobId, p);
        _report("openJob");

        vm.prank(caller);
        usdc.approve(address(escrow), BUDGET);
        vm.startStateDiffRecording();
        vm.prank(caller);
        escrow.fund(jobId, address(usdc), BUDGET, "");
        _report("fund (escrow call by the client)");

        bytes32 cA = ae.commitmentOf(jobId, provA, HASH_X, SALT_A);
        bytes32 cB = ae.commitmentOf(jobId, provB, HASH_X, SALT_B);
        vm.startStateDiffRecording();
        vm.prank(provA);
        ae.commit(jobId, cA);
        _report("commit (first)");
        vm.startStateDiffRecording();
        vm.prank(provB);
        ae.commit(jobId, cB);
        _report("commit (second)");
        vm.startStateDiffRecording();
        vm.prank(provA);
        ae.reveal(jobId, HASH_X, SALT_A);
        _report("reveal (first)");
        vm.startStateDiffRecording();
        vm.prank(provB);
        ae.reveal(jobId, HASH_X, SALT_B);
        _report("reveal (second)");
        vm.startStateDiffRecording();
        ae.finalize(jobId);
        _report("finalize (Passed, two payments)");
    }

    function _report(string memory label) internal {
        Vm.AccountAccess[] memory accesses = vm.stopAndReturnStateDiff();
        address[4] memory who = [address(ae), address(escrow), address(usdc), seat];
        string[4] memory names = ["evaluator", "escrow", "token", "seat"];
        emit log_string(label);
        for (uint256 w = 0; w < 4; w++) {
            uint256 created;
            uint256 changed;
            uint256 cleared;
            for (uint256 i = 0; i < accesses.length; i++) {
                Vm.StorageAccess[] memory sa = accesses[i].storageAccesses;
                for (uint256 k = 0; k < sa.length; k++) {
                    if (sa[k].account != who[w] || !sa[k].isWrite || sa[k].reverted) continue;
                    if (sa[k].previousValue == sa[k].newValue) continue;
                    if (sa[k].previousValue == bytes32(0)) created++;
                    else if (sa[k].newValue == bytes32(0)) cleared++;
                    else changed++;
                }
            }
            if (created + changed + cleared != 0) {
                emit log_named_string(
                    string.concat("  ", names[w]),
                    string.concat(
                        vm.toString(created),
                        " new, ",
                        vm.toString(changed),
                        " changed, ",
                        vm.toString(cleared),
                        " cleared"
                    )
                );
            }
        }
    }
}
