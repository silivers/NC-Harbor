
¶
message/msg_fight.protoproto_csmsgmessage/error_code.protoobject/fight_object.proto"
CS_FIGHT_Match"X
SC_FIGHT_Match(
ret (2.proto_csmsg.ErrorCodeRret
	ExpiredTm (R	ExpiredTm"Q
CS_FIGHT_DuelInvitation
defender (Rdefender
roomType (RroomType"w
SC_FIGHT_DuelInvitation(
ret (2.proto_csmsg.ErrorCodeRret
duelId (RduelId
expireTm (RexpireTm"â
SC_FIGHT_DuelInviationNtf
attacker (Rattacker
	expiredTm (R	expiredTm
duelId (RduelId
roomType (RroomType"æ
SC_FIGHT_CreateRoomNtf
roomId (RroomId
PvpAddr (	RPvpAddr
token (	Rtoken(
ret (2.proto_csmsg.ErrorCodeRret2
roomInfo (2.proto_object.RoomInfoRroomInfo"e
CS_FIGHT_DuelAccept
duelId (RduelId
attacker (Rattacker
roomType (RroomType"[
SC_FIGHT_DuelAccept(
ret (2.proto_csmsg.ErrorCodeRret
defender (Rdefender"L
SC_FIGHT_DuelAcceptNtf
duelId (RduelId
defender (Rdefender"(
CS_PVP_Test_CreateRoom
op (Rop"N
SC_FIGHT_EnterPickStateNtf
roomType (RroomType
endTm (RendTm"a
CS_FIGHT_PickHero
heroIds (RheroIds
duelId (RduelId
roomType (RroomType"=
SC_FIGHT_PickHero(
ret (2.proto_csmsg.ErrorCodeRret"F
SC_FIGHT_PickHeroNtf.
info (2.proto_object.PickHeroInfoRinfo"7
CS_FIGHT_FriendInvitationToggle
state (Rstate"K
SC_FIGHT_FriendInvitationToggle(
ret (2.proto_csmsg.ErrorCodeRret"ê
SC_FIGHT_OverNtf,
data (2.proto_object.Fight.elemRdata0
winner (2.proto_object.Fight.elemRwinner
	winnerUid (R	winnerUid"-
CS_FIGHT_DuelCancel
duelId (RduelId"
SC_FIGHT_DuelCancel"0
SC_FIGHT_DuelCancelNtf
duelId (RduelId".
CS_FIGHT_DuelDecline
duelId (RduelId"
SC_FIGHT_DuelDecline"1
SC_FIGHT_DuelDeclineNtf
duelId (RduelId"%
SC_UserOfflineNtf
uid (RuidBZproto/proto_csmsgbproto3