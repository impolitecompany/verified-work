// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;

import {Test} from "forge-std/Test.sol";
import {ERC1967Proxy} from "@openzeppelin/contracts/proxy/ERC1967/ERC1967Proxy.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {ERC8183} from "erc8183/ERC8183.sol";
import {MockUSDC} from "erc8183/mocks/MockUSDC.sol";

import {AgreementEvaluator} from "../../src/AgreementEvaluator.sol";
import {IReputationSink} from "../../src/IReputationSink.sol";
import {EvaluatorDeployer} from "../utils/EvaluatorDeployer.sol";

/**
 * @dev Concrete deployment shared by the Halmos suites: the REAL vendored ERC-8183 escrow behind its
 *      ERC1967Proxy, the REAL AgreementEvaluator behind its ERC1967Proxy (UUPS), the seat it deploys, and
 *      MockUSDC. Nothing is modelled: Halmos executes the same bytecode as `forge test`, including both
 *      proxy delegatecalls. Addresses, deadlines and the job id are concrete; what each proof makes
 *      symbolic is stated on the proof.
 */
abstract contract SymbolicBase is Test {
    uint256 constant T0 = 1_800_000_000;
    uint256 constant TRUSTED_WINDOW = 3600;
    uint256 constant SETTLE_WINDOW = 3600;
    uint48 constant COMMIT_DEADLINE = uint48(T0 + 100);
    uint48 constant REVEAL_DEADLINE = uint48(T0 + 200);
    uint48 constant EXPIRED_AT = uint48(T0 + 200 + 3600 + 3600);
    uint256 constant TRUSTED_DEADLINE = T0 + 200 + 3600;
    bytes32 constant TASK = keccak256("math.arith.v0");
    bytes32 constant SALT_A = keccak256("salt a");
    bytes32 constant SALT_B = keccak256("salt b");

    address constant ADMIN = address(0xAD0001);
    address constant OWNER = address(0xAD0002);
    address constant TREASURY = address(0xFEE001);
    address constant CALLER = address(0xCA11E4);
    address constant PROV_A = address(0xA0000A);
    address constant PROV_B = address(0xB0000B);
    address constant TRUSTED = address(0x7000ED);

    ERC8183 escrow;
    MockUSDC usdc;
    AgreementEvaluator ae;
    address seat;

    function setUp() public virtual {
        vm.warp(T0);
        usdc = new MockUSDC();
        ERC8183 impl = new ERC8183();
        escrow =
            ERC8183(address(new ERC1967Proxy(address(impl), abi.encodeCall(ERC8183.initialize, (TREASURY, ADMIN)))));
        ae = EvaluatorDeployer.deploy(
            escrow,
            IERC20(address(usdc)),
            IReputationSink(address(0)),
            OWNER,
            TREASURY,
            250,
            TRUSTED_WINDOW,
            SETTLE_WINDOW
        );
        seat = address(ae.seat());
        vm.prank(ADMIN);
        escrow.setHookWhitelist(address(ae), true);
        vm.prank(ADMIN);
        escrow.setPaymentTokenAllowed(address(usdc), true);
    }

    function _setPrices(uint256 pA, uint256 pB, uint256 pT) internal {
        vm.prank(PROV_A);
        ae.setPrice(TASK, pA);
        vm.prank(PROV_B);
        ae.setPrice(TASK, pB);
        vm.prank(TRUSTED);
        ae.setPrice(TASK, pT);
    }

    function _params(uint256 budget) internal pure returns (AgreementEvaluator.OpenParams memory) {
        return AgreementEvaluator.OpenParams({
            providerA: PROV_A,
            providerB: PROV_B,
            trustedProvider: TRUSTED,
            taskClass: TASK,
            specHash: bytes32(uint256(1)),
            budget: budget,
            maxPriceA: type(uint256).max,
            maxPriceB: type(uint256).max,
            maxPriceTrusted: type(uint256).max,
            commitDeadline: COMMIT_DEADLINE,
            revealDeadline: REVEAL_DEADLINE
        });
    }

    /// @dev createJob, openJob, fund. Returns the job id (1 for the first job).
    function _open(uint256 budget) internal returns (uint256 jobId) {
        usdc.mint(CALLER, budget);
        vm.prank(CALLER);
        jobId = escrow.createJob(seat, address(ae), EXPIRED_AT, "job", address(ae), 0);
        vm.prank(CALLER);
        ae.openJob(jobId, _params(budget));
        vm.prank(CALLER);
        usdc.approve(address(escrow), budget);
        vm.prank(CALLER);
        escrow.fund(jobId, address(usdc), budget, "");
    }

    function _commit(uint256 jobId, address who, bytes32 h, bytes32 salt) internal {
        bytes32 c = keccak256(abi.encodePacked(block.chainid, address(ae), jobId, who, h, salt));
        vm.prank(who);
        ae.commit(jobId, c);
    }

    function _reveal(uint256 jobId, address who, bytes32 h, bytes32 salt) internal {
        vm.prank(who);
        ae.reveal(jobId, h, salt);
    }

    function _stored(uint256 jobId) internal view returns (uint8) {
        return uint8(ae.getJob(jobId).state);
    }
}
