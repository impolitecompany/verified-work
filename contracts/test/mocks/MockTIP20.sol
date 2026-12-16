// SPDX-License-Identifier: GPL-3.0-only
pragma solidity ^0.8.28;

/**
 * @title MockTIP20
 * @dev Test stand-in for a TIP-20 precompile token (6 decimals, `transfer` / `approve` return true).
 *      It models the behaviours of the real token that matter to WorkSettlement:
 *        - the channel reserve moves a payer's tokens without an allowance (`systemTransfer`), as the
 *          precompile does natively;
 *        - an issuer can blacklist an account or pause the token (transfers revert);
 *        - a recipient's receive policy can divert a transfer to a guard address without reverting;
 *        - optionally, a hostile token calls back into another contract during `transfer`.
 */
contract MockTIP20 {
    string public name = "Mock USD";
    string public symbol = "mUSD";
    uint8 public constant decimals = 6;
    address public constant RESERVE = 0x4d50500000000000000000000000000000000000;

    uint256 public totalSupply;
    mapping(address => uint256) public balanceOf;
    mapping(address => mapping(address => uint256)) public allowance;

    mapping(address => bool) public blacklisted;
    bool public paused;
    mapping(address => address) public divertTo;

    address public hookTarget;
    bytes public hookData;
    bool public hookResult;
    bytes public hookReturn;

    event Transfer(address indexed from, address indexed to, uint256 amount);
    event Approval(address indexed owner, address indexed spender, uint256 amount);

    error PolicyForbids();
    error ContractPaused();
    error InsufficientBalance();
    error InsufficientAllowance();
    error NotReserve();

    function mint(address to, uint256 amount) external {
        balanceOf[to] += amount;
        totalSupply += amount;
        emit Transfer(address(0), to, amount);
    }

    function setBlacklisted(address account, bool value) external {
        blacklisted[account] = value;
    }

    function setPaused(bool value) external {
        paused = value;
    }

    function setDivert(address recipient, address guard) external {
        divertTo[recipient] = guard;
    }

    /// @dev Makes every later `transfer` call `target` with `data` first and record the result.
    function setHook(address target, bytes calldata data) external {
        hookTarget = target;
        hookData = data;
    }

    function approve(address spender, uint256 amount) external returns (bool) {
        allowance[msg.sender][spender] = amount;
        emit Approval(msg.sender, spender, amount);
        return true;
    }

    function transfer(address to, uint256 amount) external returns (bool) {
        if (hookTarget != address(0)) {
            (hookResult, hookReturn) = hookTarget.call(hookData);
        }
        _move(msg.sender, to, amount);
        return true;
    }

    function transferFrom(address from, address to, uint256 amount) external returns (bool) {
        uint256 allowed = allowance[from][msg.sender];
        if (allowed < amount) revert InsufficientAllowance();
        if (allowed != type(uint256).max) allowance[from][msg.sender] = allowed - amount;
        _move(from, to, amount);
        return true;
    }

    /// @dev The reserve precompile's native movement: no allowance.
    function systemTransfer(address from, address to, uint256 amount) external {
        if (msg.sender != RESERVE) revert NotReserve();
        _move(from, to, amount);
    }

    function _move(address from, address to, uint256 amount) private {
        if (paused) revert ContractPaused();
        if (blacklisted[from] || blacklisted[to]) revert PolicyForbids();
        if (balanceOf[from] < amount) revert InsufficientBalance();
        address guard = divertTo[to];
        if (guard != address(0)) to = guard;
        balanceOf[from] -= amount;
        balanceOf[to] += amount;
        emit Transfer(from, to, amount);
    }
}
