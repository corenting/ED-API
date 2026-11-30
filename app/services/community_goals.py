import datetime

from cachier import cachier
from dateutil.parser import parse
from loguru import logger
from sqlalchemy.orm import Session as OrmSession

from app import __version__
from app.config import DEBUG, INARA_API_KEY
from app.database.community_goal_status import CommunityGoalStatus
from app.database.database import Session
from app.helpers.fcm import send_fcm_notification
from app.helpers.niquests import get_niquests_session
from app.models.community_goals import CommunityGoal
from app.models.exceptions import ContentFetchingError

INARA_STATUS_OK = 200


@cachier(stale_after=datetime.timedelta(minutes=10))
def _get_community_goals_from_inara() -> dict:
    request_body = {
        "header": {
            "appName": "EDCompanion",
            "appVersion": __version__,
            "isDeveloped": DEBUG,
            "APIkey": INARA_API_KEY,
        },
        "events": [
            {
                "eventName": "getCommunityGoalsRecent",
                "eventTimestamp": datetime.datetime.now(tz=datetime.UTC).isoformat(),
                "eventData": [],
            }
        ],
    }

    # Get API
    with get_niquests_session() as session:
        res = session.post("https://inara.cz/inapi/v1/", json=request_body)

    return res.json()


class CommunityGoalsService:
    def get_community_goals(self) -> list[CommunityGoal]:
        """Get latest community goals informations."""
        inara_res: dict = _get_community_goals_from_inara()  # type: ignore (cachier wrapper looses type hints)
        if (
            inara_res.get("header", {}).get("eventStatus", None) != INARA_STATUS_OK
            and inara_res.get("events", [{}])[0].get("eventStatus") != INARA_STATUS_OK
        ):
            raise ContentFetchingError()

        # Return empty if no CGs running
        if "eventData" not in inara_res["events"][0]:
            return []

        return [
            CommunityGoal(
                contributors=event["contributorsNum"],
                current_tier=event["tierReached"],
                description=event["goalDescriptionText"],
                end_date=parse(event["goalExpiry"]),
                last_update=parse(event["lastUpdate"]),
                objective=event["goalObjectiveText"],
                ongoing=not event["isCompleted"],
                reward=event["goalRewardText"],
                station=event["stationName"],
                system=event["starsystemName"],
                max_tier=event["tierMax"],
                title=event["communitygoalName"],
                id=event["communitygoalGameID"],
            )
            for event in inara_res["events"][0]["eventData"]
        ]

    def _send_notification_for_change(
        self, change_type: str, notification: dict[str, str]
    ) -> None:
        if send_fcm_notification(change_type, notification["title"], notification):
            logger.info("FCM notification sent")
        else:
            logger.error("Failed to send FCM message")

    @staticmethod
    def _notification_data(goal: CommunityGoalStatus) -> dict[str, str]:
        return {
            "title": goal.title,
            "current_tier": str(goal.current_tier),
            "date": datetime.datetime.now(tz=datetime.UTC).isoformat(),
        }

    def _detect_changes(
        self, previous: list[CommunityGoalStatus], latest: list[CommunityGoalStatus]
    ) -> list[tuple[str, dict[str, str]]]:
        """Compare previous and latest data.

        Return a list of (change type, notification data) tuples.
        """
        changes: list[tuple[str, dict[str, str]]] = []
        for goal in latest:
            logger.info(f"Checking for updates for {goal.title}...")
            previous_goal = next((x for x in previous if x.id == goal.id), None)

            # New goal
            if previous_goal is None:
                logger.info(
                    f"Goal {goal.title} started", extra={"community_goal": goal}
                )
                changes.append(("new_goal", self._notification_data(goal)))
                continue

            # Goal already finished: the state is final, so never
            # send notifications for it again, even if the API says otherwise
            if previous_goal.is_finished:
                logger.info(f"Goal {goal.title} already finished, ignoring API data")
                continue

            # Finished goal
            if goal.is_finished:
                logger.info(
                    f"Goal {goal.title} finished", extra={"community_goal": goal}
                )
                changes.append(("finished_goal", self._notification_data(goal)))
                continue

            # Check if new tier
            if goal.current_tier > previous_goal.current_tier:
                logger.info(
                    f"Goal {goal.title} changed tier ({goal.current_tier} from {previous_goal.current_tier})",
                    extra={"community_goal": goal},
                )
                changes.append(("new_tier", self._notification_data(goal)))
                continue

            logger.info(f"No updates for {goal.title}")

        return changes

    def _store_updated_data(
        self,
        session: OrmSession,
        latest_data: list[CommunityGoalStatus],
        previous_data: list[CommunityGoalStatus] | None,
    ) -> None:
        # If no previous data, store all
        if previous_data is None:
            for item in latest_data:
                session.add(item)
            return

        # Else compare to not store bad data
        for item in latest_data:
            previous_item = next((x for x in previous_data if x.id == item.id), None)

            # No previous item, store
            if previous_item is None:
                session.add(item)
                continue

            # Already finished goal: the state is final, so never change it
            # again, even if the API says otherwise
            if previous_item.is_finished:
                continue

            # previous_item is the same object as the db one (same session)
            db_item = previous_item

            # Finished goal: always store the finished state (it is final),
            # even if the API also reports a lower tier
            if item.is_finished:
                db_item.last_update = item.last_update
                db_item.is_finished = True
                db_item.current_tier = max(
                    previous_item.current_tier, item.current_tier
                )
                db_item.title = item.title
                continue

            # If previous has bigger tier, don't save new one
            if previous_item.current_tier > item.current_tier:
                continue

            # Else, update
            db_item.last_update = item.last_update
            db_item.is_finished = item.is_finished
            db_item.current_tier = item.current_tier
            db_item.title = item.title

    def send_notifications(self) -> None:
        """Send a FCM notification with CGs changes."""
        logger.info("Checking for CGs changes...")

        # First get latest data
        goals: list[CommunityGoal] = self.get_community_goals()
        data_to_save = [
            CommunityGoalStatus(
                id=goal.id,
                last_update=goal.last_update,
                is_finished=not goal.ongoing,
                current_tier=goal.current_tier,
                title=goal.title,
            )
            for goal in goals
            if goal.title
        ]

        # Get previous data from db, store the new state, and only then send
        # the notifications: a notification is sent at most once per
        # persisted state change, so a goal marked finished can never
        # trigger notifications again
        with Session.begin() as session:
            previous_data = session.query(CommunityGoalStatus).all()

            # If no previous data, write it and exit
            if len(previous_data) == 0:
                self._store_updated_data(session, data_to_save, None)
                return

            # Else detect changes and store the new data
            changes = self._detect_changes(previous_data, data_to_save)
            self._store_updated_data(session, data_to_save, previous_data)

        # Send the notifications only after the new state is committed
        for change_type, notification in changes:
            self._send_notification_for_change(change_type, notification)
