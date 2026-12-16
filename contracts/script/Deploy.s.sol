// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;

import {Script} from "forge-std/Script.sol";
import {VmSafe} from "forge-std/Vm.sol";
import {ERC1967Proxy} from "@openzeppelin/contracts/proxy/ERC1967/ERC1967Proxy.sol";
import {WorkSettlement} from "../src/WorkSettlement.sol";

/**
 * @title Deploy
 * @dev Deploys WorkSettlement (implementation + ERC1967Proxy) and allowlists the payment tokens of the
 *      chain. Owner and treasury are the broadcaster. Fee 200 bps, trusted window 3600 s.
 *
 *      Chains: 31337 (local anvil; no token is allowlisted, there is none) and 42431 (Tempo testnet;
 *      OUSD and USDC.e, each only after checking that the address has code). Every other chain is
 *      refused. No mid or trusted provider is allowlisted: the owner does that with `setMidProvider`
 *      and `setTrustedProvider`. The flat fee is zero and the deposit caps are off after deployment
 *      (`setFlatFee`, `setCaps`). Where caps are wanted from the first deposit on, set them before a
 *      token is allowlisted: no token can come in before that.
 *
 *      The script takes no secrets, reads no environment variables and no files. The signer comes from
 *      forge at run time (`--account <keystore name>`); without `--broadcast` nothing is sent.
 *
 *      Dry run (what tools/deploy-dry-run.sh does against an anvil it starts itself):
 *        forge script script/Deploy.s.sol --rpc-url http://127.0.0.1:8546 --sender <address>
 *      Tempo testnet, by the operator:
 *        forge script script/Deploy.s.sol --rpc-url https://rpc.moderato.tempo.xyz --account <name> --broadcast
 *      The implementation is about 18.5 kB; on Tempo its creation costs about 19.8M gas (1,000 gas per
 *      byte), below the 30M per-transaction limit.
 *
 *      Writes deployments/<chainId>.json. `broadcast` in that file is false for a simulation, in which
 *      case the addresses are only what a broadcast from the same sender and nonce would produce.
 */
contract Deploy is Script {
    uint256 public constant FEE_BPS = 200;
    uint256 public constant TRUSTED_WINDOW = 3600;

    uint256 internal constant TEMPO_TESTNET = 42431;
    address internal constant TESTNET_OUSD = 0x20c0000000000000000000006a37DA5C996874BE;
    address internal constant TESTNET_USDCE = 0x20C0000000000000000000009e8d7eB59B783726;

    struct Deployment {
        address deployer;
        address implementation;
        address settlement;
        address[] tokens;
    }

    error ChainNotAllowed(uint256 chainId);
    error TokenHasNoCode(address token);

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

    function tokensOf(uint256 chainId) public pure returns (address[] memory tokens) {
        if (chainId == TEMPO_TESTNET) {
            tokens = new address[](2);
            tokens[0] = TESTNET_OUSD;
            tokens[1] = TESTNET_USDCE;
        }
    }

    function _requireAllowedChain() internal view {
        if (block.chainid != 31337 && block.chainid != TEMPO_TESTNET) revert ChainNotAllowed(block.chainid);
    }

    function _deploy(address deployer) internal returns (Deployment memory d) {
        d.deployer = deployer;
        d.tokens = tokensOf(block.chainid);
        for (uint256 i; i < d.tokens.length; ++i) {
            if (d.tokens[i].code.length == 0) revert TokenHasNoCode(d.tokens[i]);
        }
        WorkSettlement implementation = new WorkSettlement();
        WorkSettlement settlement = WorkSettlement(
            address(
                new ERC1967Proxy(
                    address(implementation),
                    abi.encodeCall(WorkSettlement.initialize, (deployer, deployer, FEE_BPS, TRUSTED_WINDOW))
                )
            )
        );
        for (uint256 i; i < d.tokens.length; ++i) {
            settlement.setTokenAllowed(d.tokens[i], true);
        }
        d.implementation = address(implementation);
        d.settlement = address(settlement);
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
        vm.serializeAddress(k, "tokens", d.tokens);
        vm.serializeAddress(k, "implementation", d.implementation);
        string memory json = vm.serializeAddress(k, "settlement", d.settlement);
        vm.writeJson(json, string.concat("deployments/", vm.toString(block.chainid), ".json"));
    }
}
