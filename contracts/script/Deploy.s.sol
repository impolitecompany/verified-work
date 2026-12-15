// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;

import {Script} from "forge-std/Script.sol";
import {VmSafe} from "forge-std/Vm.sol";
import {ERC1967Proxy} from "@openzeppelin/contracts/proxy/ERC1967/ERC1967Proxy.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {ERC8183} from "erc8183/ERC8183.sol";
import {MockUSDC} from "erc8183/mocks/MockUSDC.sol";

import {AgreementEvaluator} from "../src/AgreementEvaluator.sol";
import {IReputationSink} from "../src/IReputationSink.sol";

/**
 * @title Deploy
 * @dev Local / testnet deployment of the whole stack: a mock 6-decimal token (MockUSDC, public mint), the
 *      ERC-8183 escrow (implementation + ERC1967Proxy), AgreementEvaluator (implementation + ERC1967Proxy)
 *      and the escrow configuration the tests perform (hook whitelist, payment token allowlist).
 *
 *      Owner, escrow admin, escrow treasury and fee treasury are all the broadcaster. No reputation sink.
 *      The script takes no secrets, reads no environment variables and no files. The signer comes from
 *      forge at run time (`--account <keystore name>`); without `--broadcast` nothing is sent.
 *
 *      Because the token is a mock that anybody can mint, the script refuses every chain that is not a
 *      local node or one of the listed testnets.
 *
 *      Dry run against a local anvil (what `make deploy-dry-run` does):
 *        forge script script/Deploy.s.sol --rpc-url http://127.0.0.1:8545 --sender <address>
 *
 *      Writes deployments/<chainId>.json. `broadcast` in that file is false for a simulation, in which
 *      case the addresses are only what a broadcast from the same sender and nonce would produce.
 */
contract Deploy is Script {
    uint16 public constant FEE_BPS = 200;
    uint256 public constant TRUSTED_WINDOW = 3600;
    uint256 public constant SETTLE_WINDOW = 3600;

    struct Deployment {
        address deployer;
        address token;
        address escrowImplementation;
        address escrow;
        address evaluatorImplementation;
        address evaluator;
        address seat;
    }

    error ChainNotAllowed(uint256 chainId);

    function run() external returns (Deployment memory d) {
        _requireAllowedChain();
        vm.startBroadcast();
        d = _deploy(msg.sender);
        vm.stopBroadcast();
        _write(d);
    }

    /// @dev The same deployment without broadcasting or writing a file, for test/DeployScript.t.sol.
    function simulate(address deployer) external returns (Deployment memory d) {
        _requireAllowedChain();
        vm.startPrank(deployer);
        d = _deploy(deployer);
        vm.stopPrank();
    }

    function _requireAllowedChain() internal view {
        uint256 id = block.chainid;
        // anvil / hardhat, Sepolia, Base Sepolia, Arbitrum Sepolia, OP Sepolia, Arc testnet
        if (
            id != 31337 && id != 11155111 && id != 84532 && id != 421614 && id != 11155420 && id != 5042002
                && id != 42431
        ) {
            revert ChainNotAllowed(id);
        }
    }

    function _deploy(address deployer) internal returns (Deployment memory d) {
        d.deployer = deployer;
        MockUSDC token = new MockUSDC();
        ERC8183 escrowImpl = new ERC8183();
        ERC8183 escrow = ERC8183(
            address(new ERC1967Proxy(address(escrowImpl), abi.encodeCall(ERC8183.initialize, (deployer, deployer))))
        );
        AgreementEvaluator evaluatorImpl = new AgreementEvaluator();
        AgreementEvaluator evaluator = AgreementEvaluator(
            address(
                new ERC1967Proxy(
                    address(evaluatorImpl),
                    abi.encodeCall(
                        AgreementEvaluator.initialize,
                        (
                            escrow,
                            IERC20(address(token)),
                            IReputationSink(address(0)),
                            deployer,
                            deployer,
                            FEE_BPS,
                            TRUSTED_WINDOW,
                            SETTLE_WINDOW
                        )
                    )
                )
            )
        );
        escrow.setHookWhitelist(address(evaluator), true);
        escrow.setPaymentTokenAllowed(address(token), true);

        d.token = address(token);
        d.escrowImplementation = address(escrowImpl);
        d.escrow = address(escrow);
        d.evaluatorImplementation = address(evaluatorImpl);
        d.evaluator = address(evaluator);
        d.seat = address(evaluator.seat());
    }

    function _write(Deployment memory d) internal {
        string memory k = "deployment";
        vm.serializeUint(k, "chainId", block.chainid);
        vm.serializeBool(k, "broadcast", vm.isContext(VmSafe.ForgeContext.ScriptBroadcast));
        vm.serializeAddress(k, "deployer", d.deployer);
        vm.serializeAddress(k, "owner", d.deployer);
        vm.serializeAddress(k, "treasury", d.deployer);
        vm.serializeUint(k, "feeBps", FEE_BPS);
        vm.serializeUint(k, "trustedWindow", TRUSTED_WINDOW);
        vm.serializeUint(k, "settleWindow", SETTLE_WINDOW);
        vm.serializeAddress(k, "token", d.token);
        vm.serializeAddress(k, "escrowImplementation", d.escrowImplementation);
        vm.serializeAddress(k, "escrow", d.escrow);
        vm.serializeAddress(k, "evaluatorImplementation", d.evaluatorImplementation);
        vm.serializeAddress(k, "evaluator", d.evaluator);
        string memory json = vm.serializeAddress(k, "seat", d.seat);
        vm.writeJson(json, string.concat("deployments/", vm.toString(block.chainid), ".json"));
    }
}
