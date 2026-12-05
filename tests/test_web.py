import csv
import io
import json
import unittest
from datetime import timedelta

from sqlalchemy import inspect, text

from app import create_app, db, experiment_design as design, upgrade_database_schema
from app.demo_data import seed_demo_data
from app.models import (
    Choice,
    ConsentSubmission,
    ImplementedOutcome,
    NBackResponse,
    NBackTask,
    Participant,
    Researcher,
    utc_now,
)
from app.nback import target_flags
from app.participant import _create_choice_schedule, _select_implemented_outcome


class WebWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app({
            "TESTING": True,
            "WTF_CSRF_ENABLED": False,
            "SECRET_KEY": "test-secret",
            "SQLALCHEMY_DATABASE_URI": "sqlite://",
        })
        self.context = self.app.app_context()
        self.context.push()
        db.create_all()
        self.client = self.app.test_client()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        db.session.remove()
        db.engine.dispose()
        self.context.pop()

    def make_participant(self, participant_id="P-TEST", is_test=False, stage="choices"):
        participant = Participant(
            participant_id=participant_id,
            random_seed=321,
            consented=True,
            age_eligible=True,
            current_stage=stage,
            is_test=is_test,
        )
        db.session.add(participant)
        db.session.flush()
        if stage == "choices":
            _create_choice_schedule(participant)
        return participant

    def consent_token(self):
        response = self.client.get("/consent")
        self.assertEqual(response.status_code, 200)
        with self.client.session_transaction() as browser_session:
            return browser_session["consent_submission_token"]

    def post_consent(self, data, **kwargs):
        data = {**data, "consent_submission_token": self.consent_token()}
        return self.client.post("/consent", data=data, **kwargs)

    def test_additive_schema_upgrade_preserves_and_marks_existing_participant(self):
        participant = Participant(participant_id="P-LEGACY", random_seed=123)
        db.session.add(participant)
        db.session.commit()
        db.session.add_all((
            Choice(
                participant_id=participant.participant_id,
                trial_number=1,
                condition_id="E1_T1",
                n_back_level=1,
                duration_minutes=1,
                alternative_reward=2.5,
                task_reward=10,
                no_task_position="left",
                task_position="right",
            ),
            Choice(
                participant_id=participant.participant_id,
                trial_number=2,
                condition_id="catch_trivial",
                n_back_level=0,
                duration_minutes=1,
                alternative_reward=0,
                task_reward=10,
                no_task_position="right",
                task_position="left",
                is_catch=True,
                catch_type="trivial",
            ),
            Choice(
                participant_id=participant.participant_id,
                trial_number=3,
                condition_id="E1_T2",
                n_back_level=1,
                duration_minutes=2,
                alternative_reward=2.5,
                task_reward=10,
                chosen_option="no_task",
                task_selected=False,
                no_task_position="left",
                task_position="right",
            ),
        ))
        db.session.commit()
        db.session.execute(text("ALTER TABLE participant DROP COLUMN experiment_version"))
        db.session.execute(text(
            "CREATE TABLE user_account ("
            "id INTEGER PRIMARY KEY, username VARCHAR(32) NOT NULL UNIQUE, "
            "password_hash VARCHAR(255) NOT NULL, participant_id VARCHAR(32), "
            "FOREIGN KEY(participant_id) REFERENCES participant(participant_id))"
        ))
        db.session.commit()
        db.session.remove()

        self.assertTrue(upgrade_database_schema())
        db.session.remove()
        record = db.session.execute(text(
            "SELECT participant_id, random_seed, experiment_version "
            "FROM participant WHERE participant_id = 'P-LEGACY'"
        )).one()
        self.assertEqual(tuple(record), ("P-LEGACY", 123, "fixed_reward_v1"))
        pending_main = db.session.execute(text(
            "SELECT alternative_reward FROM choice WHERE participant_id = 'P-LEGACY' AND trial_number = 1"
        )).scalar_one()
        pending_catch = db.session.execute(text(
            "SELECT alternative_reward FROM choice WHERE participant_id = 'P-LEGACY' AND trial_number = 2"
        )).scalar_one()
        completed = db.session.execute(text(
            "SELECT alternative_reward FROM choice WHERE participant_id = 'P-LEGACY' AND trial_number = 3"
        )).scalar_one()
        self.assertEqual(pending_main, 3)
        self.assertEqual(pending_catch, 1)
        self.assertEqual(completed, 2.5)
        self.assertNotIn("user_account", inspect(db.engine).get_table_names())
        self.assertFalse(upgrade_database_schema())

    def test_existing_fixed_reward_participant_keeps_legacy_schedule(self):
        participant = Participant(
            participant_id="P-OLD-DESIGN",
            random_seed=123,
            experiment_version=design.LEGACY_EXPERIMENT_VERSION,
            current_stage="practice_rating",
        )
        db.session.add(participant)
        db.session.flush()
        _create_choice_schedule(participant)
        choices = Choice.query.filter_by(participant_id=participant.participant_id).all()
        main = [choice for choice in choices if not choice.is_catch]
        self.assertEqual(len(main), 80)
        self.assertEqual(len(choices), 86)
        self.assertEqual({choice.task_reward for choice in choices}, {10.0})
        self.assertTrue(all(choice.condition_id.startswith("E") for choice in main))
        assigned_offers = [choice.alternative_reward for choice in choices if choice.alternative_reward is not None]
        self.assertTrue(all(offer >= 1 for offer in assigned_offers))
        self.assertTrue(all(float(offer).is_integer() for offer in assigned_offers))

    def test_demo_data_uses_all_reward_levels_and_reward_bounded_offers(self):
        self.assertEqual(seed_demo_data(), 3)
        choices = Choice.query.join(Participant).filter(Participant.is_test.is_(True)).all()
        self.assertEqual(len(choices), 3 * 150)
        main = [choice for choice in choices if not choice.is_catch]
        self.assertEqual({choice.task_reward for choice in main}, set(design.TASK_REWARDS))
        self.assertTrue(all(1 <= choice.alternative_reward <= choice.task_reward for choice in main))
        self.assertTrue(all(float(choice.alternative_reward).is_integer() for choice in main))

    def test_underage_consent_is_recorded_and_terminated(self):
        welcome = self.client.get("/")
        self.assertIn(b"150", welcome.data)
        self.assertNotIn("25–30 min".encode(), welcome.data)
        response = self.post_consent({
            "age_confirmed": "no", "read_confirmed": "yes", "agree_confirmed": "yes"
        })
        self.assertEqual(response.status_code, 200)
        participant = Participant.query.one()
        self.assertFalse(participant.age_eligible)
        self.assertEqual(participant.status, "excluded")
        with self.client.session_transaction() as browser_session:
            self.assertNotIn("participant_id", browser_session)

    def test_declined_consent_creates_no_participant_or_consent_record(self):
        for field in ("read_confirmed", "agree_confirmed"):
            with self.subTest(field=field):
                data = {
                    "age_confirmed": "yes",
                    "read_confirmed": "yes",
                    "agree_confirmed": "yes",
                }
                data[field] = "no"
                response = self.post_consent(data)

                self.assertEqual(response.status_code, 200)
                self.assertIn(b"No study responses or participant record", response.data)
                self.assertEqual(Participant.query.count(), 0)
                self.assertEqual(ConsentSubmission.query.count(), 0)
                with self.client.session_transaction() as browser_session:
                    self.assertNotIn("participant_id", browser_session)
                    self.assertNotIn("consent_submission_token", browser_session)

    def test_welcome_embeds_local_study_explainer_video(self):
        response = self.client.get("/")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b'<nav class="site-nav" aria-label="Main navigation">', response.data)
        self.assertIn(b'href="/research">Research</a>', response.data)
        self.assertIn(b"Explore the mathematical models behind the study and see how different approaches perform in predicting human decisions.", response.data)
        self.assertIn(b'href="/research">Explore the research', response.data)
        self.assertIn(b"/static/HowTo.mp4", response.data)
        self.assertIn(b"See how the study works", response.data)
        self.assertIn(b"Explore how people make decisions when rewards, time and mental effort compete.", response.data)
        self.assertIn("25–35 minutes".encode(), response.data)
        self.assertIn(b"depending on your individual response speed", response.data)
        self.assertNotIn(b"Mobile + desktop", response.data)
        self.assertIn(b"How participation works", response.data)
        self.assertIn(b"About the research", response.data)
        self.assertIn(b'id="open-study-video"', response.data)
        self.assertIn(b'id="study-video-dialog"', response.data)
        self.assertIn(b"<video controls", response.data)
        self.assertNotIn(b"autoplay", response.data.lower())
        video = self.client.get("/static/HowTo.mp4")
        self.assertEqual(video.status_code, 200)
        self.assertTrue(video.mimetype.startswith("video/"))
        video.close()

    def test_research_page_renders_models_results_and_preliminary_aggregates(self):
        response = self.client.get("/research")
        response_text = response.get_data(as_text=True)

        self.assertEqual(response.status_code, 200)
        for content in (
            "Modelling Cognitive Effort and Decision-Making",
            "Three competing mathematical models exploring how reward, cognitive effort and task duration relate to human decision-making.",
            "z = a + bR + cT + dE + eX",
            "z = a + bR + cT + dE + eX + fTE",
            "z = c + dSV + eX",
            "SV = R",
            "P(Task) = σ(z)",
            "62.31%",
            "5539.51",
            "62.62%",
            "5555.76",
            "62.89%",
            "5585.53",
            "5541.51",
            "5605.45",
            "60.99%",
            "60.97%",
            "61.46%",
            "60.74%",
            "0.653019",
            "0.661496",
            "0.652367",
            "0.661895",
            "0.234273",
            "0.648738",
            "0.667852",
            "0.236998",
            "0.644644",
            "0.668466",
            "0.237309",
            "0.641685",
            "0.668729",
            "0.237191",
            "Preferred by AIC",
            "0.5 probability threshold",
            "Preliminary analysis results",
            "Completed participants",
            "4,320",
            "43.5%",
            "Each completed participant answered 240 regular trials (mean 240; SD 0).",
            "M1, the linear model, achieved the lowest AIC and BIC, indicating the best balance between model fit and complexity.",
            "Participant-level cross-validation also favoured M1 on AUC, log loss and Brier score, although M4 and M5 achieved slightly higher classification accuracy.",
            "These preliminary findings suggest that the linear model currently provides the strongest overall predictive performance among the five candidates.",
            "However, the analysis is based on 18 completed participants, so further data collection and validation are needed before drawing stronger conclusions.",
        ):
            self.assertIn(content, response_text)
        self.assertNotIn("β", response_text)
        self.assertNotIn("participant_id", response_text)
        self.assertEqual(Participant.query.count(), 0)

    def test_consent_discloses_rewards_voluntariness_privacy_retention_and_contact(self):
        response = self.client.get("/consent")
        self.assertEqual(response.status_code, 200)
        for disclosure in (
            "Make 150 reward choices (144 main choices and 6 catch trials)",
            "Credits are just points used in this experiment",
            "Your decision will not affect your friendship with the researcher",
            "randomly generated participant codes",
            "Your IP address is not stored in the study database",
            "retained indefinitely",
            "withdrawal/deletion is no longer available",
            "de-identified datasets",
            "The memory tasks may cause some mental fatigue or frustration",
            "contact.atharvak.dev@gmail.com",
        ):
            self.assertIn(disclosure.encode(), response.data)

    def test_instructions_embed_local_n_back_video(self):
        participant = self.make_participant(participant_id="P-VIDEO", stage="instructions")
        with self.client.session_transaction() as browser_session:
            browser_session["participant_id"] = participant.participant_id

        response = self.client.get("/instructions")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"/static/nback.mp4", response.data)
        self.assertIn(b"<video controls", response.data)
        video = self.client.get("/static/nback.mp4")
        self.assertEqual(video.status_code, 200)
        self.assertTrue(video.mimetype.startswith("video/"))
        video.close()

    def test_free_practice_shows_rule_for_each_n_back_level(self):
        participant = self.make_participant(participant_id="P-NBACK-RULES", stage="practice")
        with self.client.session_transaction() as browser_session:
            browser_session["participant_id"] = participant.participant_id
        rule_text = {
            0: b"Match only when the letter is X.",
            1: b"same as the one immediately before it.",
            2: b"same as the one two positions earlier.",
            3: b"same as the one three positions earlier.",
        }

        for level, expected_rule in rule_text.items():
            with self.subTest(level=level):
                response = self.client.get(f"/practice/free/{level}")
                self.assertEqual(response.status_code, 200)
                self.assertIn(expected_rule, response.data)
                self.assertIn(b"No response counts as No match.", response.data)

    def test_active_participant_session_persists_across_refresh(self):
        response = self.post_consent({
            "age_confirmed": "yes", "read_confirmed": "yes", "agree_confirmed": "yes"
        })
        self.assertEqual(response.status_code, 302)
        with self.client.session_transaction() as browser_session:
            self.assertTrue(browser_session.permanent)
            participant_id = browser_session["participant_id"]
        resumed = self.client.get("/resume")
        self.assertEqual(resumed.status_code, 302)
        self.assertIn("/instructions", resumed.location)
        self.assertEqual(db.session.get(Participant, participant_id).current_stage, "instructions")

    def test_test_mode_sessions_are_marked_and_visibly_labelled(self):
        self.app.config["EXPERIMENT_TEST_MODE"] = True
        response = self.post_consent({
            "age_confirmed": "yes", "read_confirmed": "yes", "agree_confirmed": "yes"
        }, follow_redirects=True)
        participant = Participant.query.one()
        self.assertTrue(participant.is_test)
        self.assertTrue(participant.participant_id.startswith("TEST-"))
        self.assertIn(b"TEST MODE", response.data)

    def test_withdrawal_removes_collected_choice_records(self):
        participant = self.make_participant(participant_id="P-WITHDRAW")
        db.session.commit()
        with self.client.session_transaction() as browser_session:
            browser_session["participant_id"] = participant.participant_id
        self.assertEqual(Choice.query.filter_by(participant_id=participant.participant_id).count(), 150)
        self.assertEqual(self.client.post("/withdraw").status_code, 200)
        self.assertEqual(Choice.query.filter_by(participant_id=participant.participant_id).count(), 0)
        self.assertIsNone(db.session.get(Participant, participant.participant_id))

    def test_withdrawn_participant_can_start_a_new_session(self):
        consent_data = {
            "age_confirmed": "yes",
            "read_confirmed": "yes",
            "agree_confirmed": "yes",
        }
        self.assertEqual(self.post_consent(consent_data).status_code, 302)
        original = Participant.query.one()
        with self.client.session_transaction() as browser_session:
            original_token = browser_session["consent_submission_token"]

        withdrawn = self.client.post("/withdraw")
        self.assertEqual(withdrawn.status_code, 200)
        self.assertIn(b"Start a new session", withdrawn.data)
        self.assertEqual(Participant.query.count(), 0)

        with self.client.session_transaction() as browser_session:
            browser_session.pop("consent_submission_token", None)
        consent_page = self.client.get("/consent")
        self.assertEqual(consent_page.status_code, 200)
        self.assertIn(b"Study information and consent", consent_page.data)
        with self.client.session_transaction() as browser_session:
            new_token = browser_session["consent_submission_token"]
        self.assertNotEqual(new_token, original_token)

        restarted = self.client.post("/consent", data={**consent_data, "consent_submission_token": new_token})
        self.assertEqual(restarted.status_code, 302)
        self.assertIn("/instructions", restarted.location)
        self.assertEqual(Participant.query.count(), 1)
        self.assertIsNone(db.session.get(Participant, original.participant_id))
        self.assertNotEqual(Participant.query.order_by(Participant.created_at.desc()).first().participant_id, original.participant_id)

    def test_participant_cannot_skip_to_choices_and_cannot_repeat_a_trial(self):
        self.assertEqual(self.client.get("/choice").status_code, 302)
        participant = self.make_participant()
        db.session.commit()
        with self.client.session_transaction() as browser_session:
            browser_session["participant_id"] = participant.participant_id
        choice_page = self.client.get("/choice")
        self.assertEqual(choice_page.status_code, 200)
        self.assertIn(b'id="chosen-option" type="hidden" name="chosen_option"', choice_page.data)
        self.assertIn(b'role="progressbar" aria-label="Study progress"', choice_page.data)
        self.assertNotIn(b"Choice 1 of 150", choice_page.data)
        first = Choice.query.filter_by(participant_id=participant.participant_id).order_by(Choice.trial_number).first()
        response = self.client.post(f"/choice/{first.trial_number}", data={
            "chosen_option": "no_task", "response_time_ms": "1200"
        })
        self.assertEqual(response.status_code, 302)
        duplicate = self.client.post(f"/choice/{first.trial_number}", data={
            "chosen_option": "task", "response_time_ms": "800"
        })
        self.assertEqual(duplicate.status_code, 409)
        self.assertEqual(Choice.query.filter_by(
            participant_id=participant.participant_id, trial_number=first.trial_number
        ).one().chosen_option, "no_task")

    def test_choice_endpoint_updates_each_condition_offer_in_both_directions(self):
        for participant_id, selected_option in (("P-UP", "task"), ("P-DOWN", "no_task")):
            participant = self.make_participant(participant_id=participant_id)
            db.session.commit()
            with self.client.session_transaction() as browser_session:
                browser_session["participant_id"] = participant.participant_id
            schedule = Choice.query.filter_by(participant_id=participant.participant_id).order_by(Choice.trial_number).all()
            first_main = next(choice for choice in schedule if not choice.is_catch)
            for choice in schedule:
                if choice.trial_number > first_main.trial_number:
                    break
                selection = selected_option if choice.id == first_main.id else (
                    "no_task" if choice.catch_type == "dominated" else "task"
                )
                response = self.client.post(f"/choice/{choice.trial_number}", data={
                    "chosen_option": selection, "response_time_ms": "900"
                })
                self.assertEqual(response.status_code, 302)
            next_same_condition = Choice.query.filter_by(
                participant_id=participant.participant_id,
                condition_id=first_main.condition_id,
                is_catch=False,
            ).filter(Choice.trial_number > first_main.trial_number).order_by(Choice.trial_number).first()
            self.assertIsNotNone(next_same_condition)
            if selected_option == "task":
                self.assertGreater(next_same_condition.alternative_reward, first_main.alternative_reward)
            else:
                self.assertLess(next_same_condition.alternative_reward, first_main.alternative_reward)

    def test_staircases_are_independent_persisted_and_ignore_catch_trials(self):
        participant = self.make_participant(participant_id="P-STAIRCASE")
        db.session.commit()
        with self.client.session_transaction() as browser_session:
            browser_session["participant_id"] = participant.participant_id
        schedule = Choice.query.filter_by(participant_id=participant.participant_id).order_by(Choice.trial_number).all()
        first_main = next(choice for choice in schedule if not choice.is_catch)

        for choice in schedule:
            if choice.trial_number >= first_main.trial_number:
                break
            before = db.session.get(Participant, participant.participant_id).adaptive_state
            self.assertTrue(choice.is_catch)
            response = self.client.post(f"/choice/{choice.trial_number}", data={
                "chosen_option": "no_task", "response_time_ms": "900"
            })
            self.assertEqual(response.status_code, 302)
            self.assertEqual(db.session.get(Participant, participant.participant_id).adaptive_state, before)

        same_dimensions_other_reward = Choice.query.filter(
            Choice.participant_id == participant.participant_id,
            Choice.is_catch.is_(False),
            Choice.n_back_level == first_main.n_back_level,
            Choice.duration_minutes == first_main.duration_minutes,
            Choice.task_reward != first_main.task_reward,
        ).order_by(Choice.task_reward).first()
        self.assertIsNotNone(same_dimensions_other_reward)
        state_before = json.loads(participant.adaptive_state)
        other_state_before = state_before[same_dimensions_other_reward.condition_id].copy()

        shown = self.client.get("/choice")
        self.assertEqual(shown.status_code, 200)
        self.assertIn(f"{int(first_main.task_reward)}".encode(), shown.data)
        self.assertIn(b'class="option-emphasis"', shown.data)
        self.assertIn(f'{first_main.n_back_level}-back'.encode(), shown.data)
        self.assertIn(f'{first_main.duration_minutes} minute'.encode(), shown.data)
        self.client.post(f"/choice/{first_main.trial_number}", data={
            "chosen_option": "task", "response_time_ms": "900"
        })
        state_after = json.loads(db.session.get(Participant, participant.participant_id).adaptive_state)
        condition_state = state_after[first_main.condition_id]
        self.assertEqual(condition_state["previous_choice"], "task")
        self.assertEqual(condition_state["step_index"], 1)
        self.assertEqual(condition_state["offers_presented"], 1)
        self.assertEqual(state_after[same_dimensions_other_reward.condition_id], other_state_before)

        next_same_condition = Choice.query.filter_by(
            participant_id=participant.participant_id,
            condition_id=first_main.condition_id,
            is_catch=False,
        ).filter(Choice.trial_number > first_main.trial_number).order_by(Choice.trial_number).first()
        self.assertGreater(next_same_condition.alternative_reward, first_main.alternative_reward)
        self.assertEqual(condition_state["current_x"], next_same_condition.alternative_reward)

        between = Choice.query.filter(
            Choice.participant_id == participant.participant_id,
            Choice.trial_number > first_main.trial_number,
            Choice.trial_number < next_same_condition.trial_number,
        ).order_by(Choice.trial_number).all()
        for choice in between:
            self.assertEqual(self.client.get("/choice").status_code, 200)
            response = self.client.post(f"/choice/{choice.trial_number}", data={
                "chosen_option": "no_task", "response_time_ms": "900"
            })
            self.assertEqual(response.status_code, 302)
        self.assertEqual(self.client.get("/choice").status_code, 200)
        state_after_interleaving = json.loads(db.session.get(Participant, participant.participant_id).adaptive_state)
        self.assertEqual(state_after_interleaving[first_main.condition_id]["current_x"], next_same_condition.alternative_reward)
        self.assertEqual(state_after_interleaving[first_main.condition_id]["offers_presented"], 2)

    def test_only_one_completed_main_choice_is_implemented_and_choice_is_preserved(self):
        participant = self.make_participant(participant_id="P-OUTCOME")
        choices = Choice.query.filter_by(participant_id=participant.participant_id).all()
        for choice in choices:
            if choice.is_catch:
                choice.chosen_option = "no_task" if choice.catch_type == "dominated" else "task"
            else:
                choice.alternative_reward = choice.alternative_reward or 5.0
                choice.chosen_option = "task" if choice.trial_number % 2 else "no_task"
            choice.task_selected = choice.chosen_option == "task"
        db.session.commit()
        _select_implemented_outcome(participant)
        first = ImplementedOutcome.query.filter_by(participant_id=participant.participant_id).one()
        self.assertFalse(first.choice.is_catch)
        self.assertEqual(first.chosen_option, first.choice.chosen_option)
        expected_credits = 0.0 if first.task_selected else first.choice.alternative_reward
        self.assertEqual(first.credits_awarded, expected_credits)
        _select_implemented_outcome(participant)
        self.assertEqual(ImplementedOutcome.query.filter_by(participant_id=participant.participant_id).count(), 1)

    def test_selected_task_credits_are_recorded_only_after_task_completion(self):
        participant = self.make_participant(participant_id="P-IMPLEMENTED")
        choices = Choice.query.filter_by(participant_id=participant.participant_id).all()
        for choice in choices:
            choice.chosen_option = "no_task" if choice.is_catch and choice.catch_type == "dominated" else "task"
            if not choice.is_catch:
                choice.alternative_reward = choice.alternative_reward or 5.0
            choice.task_selected = choice.chosen_option == "task"
        db.session.commit()
        _select_implemented_outcome(participant)
        outcome = ImplementedOutcome.query.filter_by(participant_id=participant.participant_id).one()
        self.assertTrue(outcome.task_selected)
        self.assertEqual(outcome.credits_awarded, 0.0)
        with self.client.session_transaction() as browser_session:
            browser_session["participant_id"] = participant.participant_id
        self.client.post("/outcome/continue")
        self.assertEqual(self.client.get("/outcome/task").status_code, 200)
        task = NBackTask.query.filter_by(participant_id=participant.participant_id, run_type="outcome").one()
        task.started_at = utc_now() - timedelta(seconds=outcome.choice.duration_minutes * 60 + 2)
        sequence = json.loads(task.sequence_json)
        flags = target_flags(task.task_level, sequence)
        responses = [
            {"response": "target" if target else "non_target", "reaction_time_ms": 450}
            for target in flags
        ]
        db.session.commit()
        result = self.client.post("/outcome/task/complete", json={"responses": responses})
        self.assertEqual(result.status_code, 200)
        db.session.refresh(outcome)
        self.assertTrue(outcome.task_completed)
        self.assertEqual(outcome.credits_awarded, outcome.choice.task_reward)

    def test_practice_task_saves_server_scored_responses_after_full_duration(self):
        participant = self.make_participant(participant_id="P-PRACTICE", stage="practice")
        participant.practice_order = "[0, 1, 2, 3]"
        db.session.commit()
        with self.client.session_transaction() as browser_session:
            browser_session["participant_id"] = participant.participant_id
        self.assertEqual(self.client.get("/practice/0").status_code, 200)
        task = NBackTask.query.filter_by(participant_id=participant.participant_id, task_level=0, run_type="practice").one()
        task.started_at = utc_now() - timedelta(seconds=62)
        sequence = json.loads(task.sequence_json)
        flags = target_flags(0, sequence)
        responses = [
            {"response": "target" if target else "non_target", "reaction_time_ms": 450}
            for target in flags
        ]
        db.session.commit()
        result = self.client.post("/practice/0/complete", json={"responses": responses})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(NBackResponse.query.filter_by(task_run_id=task.id).count(), len(sequence))
        self.assertTrue(all(response.accuracy for response in NBackResponse.query.filter_by(task_run_id=task.id).all()))
        self.assertEqual(db.session.get(Participant, participant.participant_id).current_stage, "practice_rating")

    def test_researcher_routes_require_authentication(self):
        response = self.client.get("/researcher/")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/researcher/login", response.location)
        self.assertEqual(self.client.get("/researcher/login").status_code, 200)

    def test_researcher_dashboard_filters_sessions_by_status(self):
        researcher = Researcher(username="status-filter")
        researcher.set_password("not-a-production-password")
        db.session.add(researcher)
        for participant_id, status in (
            ("P-STATUS-PROGRESS", "in_progress"),
            ("P-STATUS-COMPLETE", "completed"),
            ("P-STATUS-EXCLUDED", "excluded"),
            ("P-STATUS-WITHDRAWN", "withdrawn"),
        ):
            participant = self.make_participant(participant_id=participant_id, stage="instructions")
            participant.status = status
        db.session.commit()
        self.client.post("/researcher/login", data={
            "username": "status-filter", "password": "not-a-production-password"
        })

        response = self.client.get("/researcher/?status=completed")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"P-STATUS-COMPLETE", response.data)
        self.assertNotIn(b"P-STATUS-PROGRESS", response.data)
        self.assertNotIn(b"P-STATUS-EXCLUDED", response.data)
        self.assertNotIn(b"P-STATUS-WITHDRAWN", response.data)

        invalid_filter = self.client.get("/researcher/?status=unknown")
        self.assertEqual(invalid_filter.status_code, 200)
        self.assertIn(b"P-STATUS-PROGRESS", invalid_filter.data)

    def test_researcher_authentication_route_does_not_apply_rate_limits(self):
        for _ in range(12):
            response = self.client.post(
                "/researcher/login", data={"username": "unknown", "password": "wrong"}
            )
            self.assertNotEqual(response.status_code, 429)

    def test_consent_retries_are_idempotent(self):
        token = self.consent_token()
        data = {
            "age_confirmed": "no",
            "read_confirmed": "yes",
            "agree_confirmed": "yes",
            "consent_submission_token": token,
        }
        for _ in range(10):
            self.assertEqual(self.client.post("/consent", data=data).status_code, 200)
        self.assertEqual(Participant.query.count(), 1)

    def test_production_requires_secure_cookies(self):
        with self.assertRaisesRegex(RuntimeError, "COOKIE_SECURE=1"):
            create_app({
                "APP_ENV": "production",
                "SECRET_KEY": "production-test-secret",
                "SESSION_COOKIE_SECURE": False,
            })

    def test_production_requires_explicit_persistent_secret_key(self):
        with self.assertRaisesRegex(RuntimeError, "persistent SECRET_KEY"):
            create_app({
                "APP_ENV": "production",
                "SECRET_KEY": None,
                "SESSION_COOKIE_SECURE": True,
            })


    def test_participant_account_routes_are_removed_and_landing_page_renders(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b"Create user account", response.data)
        self.assertNotIn(b"Sign in to resume", response.data)
        self.assertEqual(self.client.get("/account/register").status_code, 404)
        self.assertEqual(self.client.get("/account/login").status_code, 404)
        self.assertEqual(self.client.post("/account/logout").status_code, 404)

    def test_researcher_debug_jumps_only_through_synthetic_sessions(self):
        researcher = Researcher(username="debugger")
        researcher.set_password("not-a-production-password")
        db.session.add(researcher)
        db.session.commit()
        self.client.post("/researcher/login", data={
            "username": "debugger", "password": "not-a-production-password"
        })
        self.assertEqual(self.client.get("/researcher/debug").status_code, 200)
        response = self.client.post("/researcher/debug/start", data={"stage": "choices"})
        self.assertEqual(response.status_code, 302)
        with self.client.session_transaction() as browser_session:
            participant_id = browser_session["participant_id"]
            self.assertTrue(browser_session["researcher_debug"])
        participant = db.session.get(Participant, participant_id)
        self.assertTrue(participant.is_test)
        detail = self.client.get(f"/researcher/participants/{participant_id}")
        self.assertEqual(detail.status_code, 200)
        self.assertIn(b"Raw N-back responses", detail.data)
        step_pages = {
            "consent": "/consent",
            "instructions": "/instructions",
            "quiz": "/quiz",
            "practice": "/practice/0",
            "practice_rating": "/practice-rating/0",
            "choices": "/choice",
            "outcome": "/outcome",
            "outcome_task": "/outcome/task",
            "final_rating": "/final-rating",
            "debrief": "/debrief",
            "complete": "/debrief",
        }
        for stage, page in step_pages.items():
            with self.subTest(stage=stage):
                self.client.post("/researcher/debug/jump", data={"stage": stage})
                self.assertEqual(self.client.get(page).status_code, 200)
        real = self.make_participant(participant_id="P-REAL-DEBUG", stage="choices")
        db.session.commit()
        with self.client.session_transaction() as browser_session:
            browser_session["participant_id"] = real.participant_id
            browser_session["researcher_debug"] = True
        self.assertEqual(
            self.client.post("/researcher/debug/jump", data={"stage": "quiz"}).status_code,
            403,
        )
        self.assertEqual(self.client.get("/researcher/participants/P-NOT-REAL").status_code, 404)

    def test_login_and_csv_exports_include_expected_columns_and_exclude_synthetic(self):
        real = Participant(participant_id="P-REAL", random_seed=1, is_test=False, current_stage="complete", status="completed")
        synthetic = Participant(participant_id="SYNTHETIC-001", random_seed=2, is_test=True, current_stage="complete")
        db.session.add_all((real, synthetic))
        db.session.flush()
        for participant, trial in ((real, 1), (synthetic, 2)):
            db.session.add(Choice(
                participant_id=participant.participant_id,
                trial_number=trial,
                condition_id="E1_T2",
                n_back_level=1,
                duration_minutes=2,
                alternative_reward=5.0,
                task_reward=10.0,
                chosen_option="task",
                task_selected=True,
                no_task_position="left",
                task_position="right",
                is_catch=False,
            ))
        researcher = Researcher(username="researcher")
        researcher.set_password("not-a-production-password")
        db.session.add(researcher)
        db.session.commit()
        self.client.post("/researcher/login", data={"username": "researcher", "password": "not-a-production-password"})
        analysis_response = self.client.get("/researcher/analysis")
        self.assertEqual(analysis_response.status_code, 200)
        self.assertIn(b"10 credits", analysis_response.data)
        self.assertNotIn(b"10.0 credits", analysis_response.data)

        exports = {
            "/researcher/export/participants.csv": ("session_creation_time", "task_reward_r"),
            "/researcher/export/choices.csv": ("alternative_reward_x", "task_reward_r"),
            "/researcher/export/nback-responses.csv": ("correct_response_target", "task_reward_r"),
            "/researcher/export/effort-ratings.csv": ("rating_0_100", "task_reward_r"),
            "/researcher/export/implemented-outcomes.csv": ("selected_trial_number", "task_reward_r"),
        }
        for path, expected_columns in exports.items():
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200, path)
            header = next(csv.reader(io.StringIO(response.get_data(as_text=True).lstrip("\ufeff"))))
            self.assertIn("participant_id", header)
            for expected_column in expected_columns:
                self.assertIn(expected_column, header)
        exported_choices = self.client.get("/researcher/export/choices.csv").get_data(as_text=True)
        self.assertIn("P-REAL", exported_choices)
        self.assertNotIn("SYNTHETIC-001", exported_choices)
        exported_row = next(row for row in csv.DictReader(io.StringIO(exported_choices.lstrip("\ufeff"))) if row["participant_id"] == "P-REAL")
        self.assertEqual(exported_row["alternative_reward_x"], "5")
        self.assertEqual(exported_row["task_reward_r"], "10")

        public_response = self.client.get("/researcher/export/public-choices.csv")
        self.assertEqual(public_response.status_code, 200)
        public_header = next(csv.reader(io.StringIO(public_response.get_data(as_text=True).lstrip("\ufeff"))))
        for omitted_column in (
            "participant_id",
            "randomisation_seed",
            "quality_flags",
            "consent_status",
            "experiment_status",
            "exclusion_reason",
            "trial_timestamp",
        ):
            self.assertNotIn(omitted_column, public_header)
        self.assertNotIn("SYNTHETIC-001", public_response.get_data(as_text=True))

    def test_completed_participant_cannot_withdraw_and_submit_retains_participant(self):
        participant = self.make_participant(participant_id="P-COMPLETED-WITHDRAW")
        participant.status = "completed"
        participant.current_stage = "complete"
        db.session.commit()
        with self.client.session_transaction() as browser_session:
            browser_session["participant_id"] = participant.participant_id

        response = self.client.post("/withdraw")

        self.assertEqual(response.status_code, 302)
        self.assertIsNotNone(db.session.get(Participant, participant.participant_id))


if __name__ == "__main__":
    unittest.main()