// SPDX-License-Identifier: MIT
pragma solidity 0.8.24;

/// @notice Gasless USDC deposits for the perps aggregator.
///
/// The user signs one EIP-3009 `ReceiveWithAuthorization` for USDC; anyone
/// (our relayer) submits it here and pays the ETH. In one transaction this
/// contract pulls `amount + fee` from the user, makes the deposit the user
/// signed for, and pays `fee` to `feeRecipient`. Either all of it happens or
/// none of it does.
///
/// The authorization's nonce is not random: it is the hash of the deposit
/// (target, calldata, amount, fee). USDC checks the signature against that
/// nonce, so a relayer that changes where the money goes simply gets a
/// rejected signature. `receiveWithAuthorization` also requires the caller to
/// be the payee (this contract), so the authorization cannot be redirected by
/// calling USDC directly.
///
/// Non-custodial: the contract holds no funds between transactions, has no
/// owner and no admin functions.
interface IUSDC {
    function receiveWithAuthorization(address from, address to, uint256 value, uint256 validAfter,
        uint256 validBefore, bytes32 nonce, uint8 v, bytes32 r, bytes32 s) external;
    function transfer(address to, uint256 value) external returns (bool);
    function approve(address spender, uint256 value) external returns (bool);
    function balanceOf(address account) external view returns (uint256);
}

contract GaslessDeposit {
    bytes32 public constant DEPOSIT_TYPEHASH =
        keccak256("GaslessDeposit(address from,uint256 amount,uint256 fee,address target,bytes data)");

    IUSDC public immutable usdc;
    address public immutable feeRecipient;
    uint256 private _locked = 1;

    event Deposited(address indexed from, address indexed target, uint256 amount, uint256 fee, bytes32 nonce);

    error Reentrancy();
    error BadTarget();
    error TransferFailed();
    error DepositCallFailed(bytes reason);
    error Overdrawn();

    constructor(IUSDC usdc_, address feeRecipient_) {
        usdc = usdc_;
        feeRecipient = feeRecipient_;
    }

    /// The EIP-3009 nonce the user signs: binds this chain, this contract and
    /// the exact deposit.
    function intentNonce(address from, uint256 amount, uint256 fee, address target, bytes calldata data)
        public view returns (bytes32)
    {
        return keccak256(abi.encode(DEPOSIT_TYPEHASH, block.chainid, address(this), from, amount, fee,
            target, keccak256(data)));
    }

    /// @param target  empty `data`: USDC is sent to `target` (a deposit address).
    ///                otherwise: `target` is approved for `amount` and called with `data`.
    function deposit(address from, uint256 amount, uint256 fee, address target, bytes calldata data,
        uint256 validBefore, uint8 v, bytes32 r, bytes32 s) external
    {
        if (_locked != 1) revert Reentrancy();
        _locked = 2;
        if (target == address(0) || target == address(this) || target == address(usdc)) revert BadTarget();

        bytes32 nonce = intentNonce(from, amount, fee, target, data);
        uint256 before = usdc.balanceOf(address(this));
        usdc.receiveWithAuthorization(from, address(this), amount + fee, 0, validBefore, nonce, v, r, s);

        if (data.length == 0) {
            if (!usdc.transfer(target, amount)) revert TransferFailed();
        } else {
            if (!usdc.approve(target, amount)) revert TransferFailed();
            (bool ok, bytes memory ret) = target.call(data);
            if (!ok) revert DepositCallFailed(ret);
            if (!usdc.approve(target, 0)) revert TransferFailed();
        }
        if (fee > 0 && !usdc.transfer(feeRecipient, fee)) revert TransferFailed();

        // Whatever the deposit call did not take goes back to the user; it can
        // never take more than this user's own money.
        uint256 left = usdc.balanceOf(address(this));
        if (left < before) revert Overdrawn();
        if (left > before && !usdc.transfer(from, left - before)) revert TransferFailed();

        emit Deposited(from, target, amount, fee, nonce);
        _locked = 1;
    }
}
