"""
Complete Scheduler Model - orchestrates negotiation process.
Converts scenario data into model inputs and generates full negotiation traces.
"""

import torch
import torch.nn as nn
import torch.nn.functional as F
from typing import Dict, List, Any, Tuple
from model.transformer import TransformerScheduler
from utils.satisfaction import SatisfactionEvaluator
import config


class SchedulerModel(nn.Module):
    """
    Complete scheduling model combining Transformer + satisfaction evaluation.
    
    This model:
    1. Takes a scenario (rooms, teacher, students)
    2. Converts to embeddings
    3. Runs negotiation (transformer attention)
    4. Evaluates satisfaction at each round
    5. Returns detailed negotiation trace
    """
    
    def __init__(self, num_slots: int = 40):
        super().__init__()
        
        self.num_slots = num_slots
        self.transformer = TransformerScheduler(
            d_model=config.MODEL_DIM,
            num_heads=config.NUM_HEADS,
            num_layers=config.NUM_LAYERS,
            d_ff=config.FEEDFORWARD_DIM,
            dropout=config.DROPOUT,
            num_slots=num_slots
        )
    
    def scenario_to_tensor(self, scenario: Dict[str, Any], 
                          slot_names: List[str]) -> Dict[str, torch.Tensor]:
        """
        Convert scenario dict to tensors for model input.
        
        Args:
            scenario: Raw scenario from ScenarioGenerator
            slot_names: List of all slot names
        
        Returns:
            Dict with batched tensors for rooms, teacher, students
        """
        slot_to_idx = {slot: i for i, slot in enumerate(slot_names)}
        
        # Initialize tensors (batch_size=1 for single scenario)
        rooms_tensor = torch.zeros(1, self.num_slots)
        teacher_tensor = torch.zeros(1, self.num_slots)
        students_tensor = torch.zeros(1, self.num_slots)
        
        rooms = scenario['room_manager']['rooms']
        teacher = scenario['teacher']
        students = scenario['students']

        # Room Manager: mark available slots
        for room in rooms:
            for slot in room['available_slots']:
                if slot in slot_to_idx:
                    rooms_tensor[0, slot_to_idx[slot]] += 1.0
        
        # Normalize by number of rooms
        if rooms:
            rooms_tensor = rooms_tensor / len(rooms)
        
        preferred_teacher_days = {slot.split('-')[0] for slot in teacher['preferred_slots']}
        preferred_teacher_hours = {slot.split('-')[1] for slot in teacher['preferred_slots']}

        # Teacher: preferred strongest, unavailable zero, related slots mildly positive.
        for slot in slot_to_idx:
            day, hour = slot.split('-')

            if slot in teacher['unavailable_slots']:
                teacher_tensor[0, slot_to_idx[slot]] = 0.0
            elif slot in teacher['preferred_slots']:
                teacher_tensor[0, slot_to_idx[slot]] = 1.0
            else:
                value = 0.2
                if day in preferred_teacher_days:
                    value += 0.15
                if hour in preferred_teacher_hours:
                    value += 0.15
                teacher_tensor[0, slot_to_idx[slot]] = value
        
        preferred_student_days = {slot.split('-')[0] for slot in students['preferred_slots']}
        preferred_student_hours = {slot.split('-')[1] for slot in students['preferred_slots']}
        student_constraints_data = students.get('constraints', {})

        for slot in slot_to_idx:
            day, hour = slot.split('-')

            if slot in students['preferred_slots']:
                students_tensor[0, slot_to_idx[slot]] = 1.0
            else:
                value = 0.25
                if day in preferred_student_days:
                    value += 0.15
                if hour in preferred_student_hours:
                    value += 0.1
                if student_constraints_data.get('preferred_days') and day in student_constraints_data['preferred_days']:
                    value += 0.1
                if student_constraints_data.get('no_early_morning') and hour in ('09:00', '10:00'):
                    value -= 0.2
                if student_constraints_data.get('no_late_afternoon') and hour in ('15:00', '16:00', '17:00'):
                    value -= 0.2
                students_tensor[0, slot_to_idx[slot]] = max(0.0, min(1.0, value))
        
        # Constraint tensors (batch_size=1, 4 features each)
        # Room constraints: [capacity_normalized, availability_ratio, room_count, occupancy_pressure]
        average_capacity = (
            sum(room['capacity'] for room in rooms) / len(rooms)
            if rooms else 0.0
        )
        average_availability = (
            sum(len(room['available_slots']) for room in rooms) / len(rooms)
            if rooms else 0.0
        )

        room_constraints = torch.tensor([[
            min(1.0, average_capacity / 100.0),
            average_availability / self.num_slots,
            min(1.0, float(len(rooms)) / 10.0),
            1.0 - min(1.0, average_availability / self.num_slots)
        ]], dtype=torch.float32)
        
        # Teacher constraints: [preference_count, unavailable_count, importance, flexibility]
        teacher_constraints = torch.tensor([[
            float(len(teacher['preferred_slots'])) / self.num_slots,
            float(len(teacher['unavailable_slots'])) / self.num_slots,
            0.8,
            max(0.0, 1.0 - (float(len(teacher['unavailable_slots'])) / self.num_slots) * 2.0)
        ]], dtype=torch.float32)
        
        # Student constraints: [preference_count, constraint_count, group_size, timing_flexibility]
        constraints = students.get('constraints', {})
        constraint_count = 0
        if constraints.get('no_early_morning'):
            constraint_count += 1
        if constraints.get('no_late_afternoon'):
            constraint_count += 1
        if constraints.get('preferred_days'):
            constraint_count += 1
        if constraints.get('max_days_per_week') is not None:
            constraint_count += 1
        
        student_constraints = torch.tensor([[
            float(len(students['preferred_slots'])) / self.num_slots,
            float(constraint_count) / 4.0,
            1.0,
            max(0.0, 1.0 - float(constraint_count) / 5.0)
        ]], dtype=torch.float32)
        
        return {
            'rooms': rooms_tensor,
            'teacher': teacher_tensor,
            'students': students_tensor,
            'room_constraints': room_constraints,
            'teacher_constraints': teacher_constraints,
            'student_constraints': student_constraints
        }

    def _get_round_profile(self, round_idx: int) -> Dict[str, Any]:
        """Return the concession profile for a negotiation round."""
        profiles = config.ROUND_PROFILES
        if round_idx < len(profiles):
            return profiles[round_idx]
        return profiles[-1]

    def _rank_slots_for_round(
        self,
        slot_logits: torch.Tensor,
        slot_names: List[str],
        evaluator: SatisfactionEvaluator,
        round_idx: int,
        previous_slots: List[str]
    ) -> List[Dict[str, Any]]:
        """
        Hybrid ranking:
        - transformer probabilities give a learned prior
        - satisfaction + feasibility decide whether the slot is a good compromise
        """
        profile = self._get_round_profile(round_idx)
        slot_probs = F.softmax(slot_logits, dim=0)
        candidates = []

        feasible_slots = set(evaluator.get_candidate_slots())

        for slot_idx, slot in enumerate(slot_names):
            metadata = evaluator.slot_metadata(slot)
            scores = evaluator.evaluate_proposal(slot, weights=profile['score_weights'])

            decision_score = (
                profile['model_weight'] * float(slot_probs[slot_idx].item())
                + (1.0 - profile['model_weight']) * scores['global']
                + profile['feasibility_bonus'] * metadata['room_ratio']
            )

            if metadata['teacher_preferred'] and metadata['student_preferred']:
                decision_score += profile['overlap_bonus']

            if metadata['same_day_match'] or metadata['same_hour_match']:
                decision_score += profile['same_day_hour_bonus']

            if slot in previous_slots:
                decision_score -= profile['repeat_penalty']

            if slot not in feasible_slots:
                decision_score -= 1.0

            candidates.append({
                'slot': slot,
                'slot_idx': slot_idx,
                'decision_score': float(decision_score),
                'scores': scores,
                'metadata': metadata,
                'model_probability': float(slot_probs[slot_idx].item())
            })

        candidates.sort(key=lambda item: item['decision_score'], reverse=True)
        return candidates

    def _choose_round_candidate(
        self,
        ranked_candidates: List[Dict[str, Any]],
        previous_slots: List[str],
        round_idx: int
    ) -> Dict[str, Any]:
        """
        Encourage visible negotiation movement in early rounds when several
        candidates are close, while still preserving the best compromise.
        """
        best = ranked_candidates[0]
        if round_idx >= len(config.ROUND_PROFILES) - 1 or not previous_slots:
            return best

        margin = 0.03
        for candidate in ranked_candidates[1:]:
            if candidate['slot'] in previous_slots:
                continue
            if candidate['decision_score'] >= best['decision_score'] - margin:
                weakest_best = min(best['scores']['room'], best['scores']['teacher'], best['scores']['student'])
                weakest_candidate = min(candidate['scores']['room'], candidate['scores']['teacher'], candidate['scores']['student'])
                if weakest_candidate >= weakest_best:
                    return candidate

        return best
    
    def forward(self, scenario: Dict[str, Any],
                slot_names: List[str]) -> Dict[str, Any]:
        """
        Run complete negotiation (single scenario).
        
        Args:
            scenario: Negotiation scenario
            slot_names: List of all slot names
        
        Returns:
            Dict with:
            - final_slot: Best proposed slot
            - negotiation_rounds: List of round details
            - success: Whether satisfied (global_score >= threshold)
        """
        # Convert scenario to tensors
        tensor_inputs = self.scenario_to_tensor(scenario, slot_names)
        
        # Get negotiation trace from transformer
        trace = self.transformer.get_negotiation_trace(tensor_inputs)
        
        # Evaluate satisfaction at each round
        evaluator = SatisfactionEvaluator(scenario, slot_names)
        
        rounds = []
        previous_slots = []
        for round_idx, layer_output in enumerate(trace, 1):
            slot_logits = layer_output['slot_logits'][0]  # Remove batch dim

            ranked_candidates = self._rank_slots_for_round(
                slot_logits=slot_logits,
                slot_names=slot_names,
                evaluator=evaluator,
                round_idx=round_idx - 1,
                previous_slots=previous_slots
            )
            selected = self._choose_round_candidate(ranked_candidates, previous_slots, round_idx - 1)

            predicted_idx = selected['slot_idx']
            proposed_slot = selected['slot']
            scores = selected['scores']
            
            # Get explanation
            explanation = self._explain_decision(
                proposed_slot,
                scores,
                scenario,
                slot_names,
                selected['metadata'],
                round_idx,
                ranked_candidates[:3]
            )
            
            # Get attention weights
            attention = layer_output['attention_weights'][0].detach().numpy()
            
            rounds.append({
                'round': round_idx,
                'proposed_slot': proposed_slot,
                'predicted_idx': predicted_idx,
                'slot_logits': slot_logits.detach().numpy(),
                'attention_weights': attention,
                'scores': scores,
                'explanation': explanation,
                'decision_score': selected['decision_score']
            })
            previous_slots.append(proposed_slot)
        
        # Final result = best compromise discovered across rounds, not simply last argmax.
        final_round = max(rounds, key=lambda item: (item['decision_score'], item['scores']['global']))
        
        return {
            'scenario_id': scenario.get('scenario_id'),
            'final_slot': final_round['proposed_slot'],
            'negotiation_rounds': rounds,
            'final_scores': final_round['scores'],
            'success': final_round['scores']['global'] >= config.SATISFACTION_THRESHOLD,
            'slot_names': slot_names
        }
    
    def _explain_decision(self, slot: str, scores: Dict[str, float],
                         scenario: Dict[str, Any], slot_names: List[str],
                         metadata: Dict[str, Any], round_idx: int,
                         top_candidates: List[Dict[str, Any]]) -> str:
        """
        Generate textual explanation of why this slot was chosen.
        
        Args:
            slot: The proposed slot
            scores: Satisfaction scores
            scenario: The scenario
            slot_names: All available slots
        
        Returns:
            Explanation string
        """
        explanation = f"Round {round_idx}: proposed {slot}. "
        
        if scores['global'] >= 0.8:
            explanation += "Excellent agreement across all agents. "
        elif scores['global'] >= 0.6:
            explanation += "Good compromise found. "
        else:
            explanation += "Negotiation still in progress. "
        
        # Add details about each agent
        reasons = []
        if scores['room'] >= 0.8:
            reasons.append("room available")
        if scores['teacher'] >= 0.8:
            reasons.append("teacher preferred")
        elif scores['teacher'] >= 0.6:
            reasons.append("teacher acceptable")
        if scores['student'] >= 0.8:
            reasons.append("students satisfied")
        elif scores['student'] >= 0.6:
            reasons.append("students can attend")
        
        if reasons:
            explanation += f"({', '.join(reasons)}). "

        if metadata['teacher_preferred'] and metadata['student_preferred']:
            explanation += "Both teacher and students explicitly prefer this slot. "
        elif metadata['room_ratio'] >= 0.6:
            explanation += "Several rooms can host this slot, which improves feasibility. "

        if len(top_candidates) > 1:
            runner_up = top_candidates[1]['slot']
            explanation += f"It ranked above nearby alternatives such as {runner_up}."
        
        return explanation
    
    def batch_negotiate(self, scenarios: List[Dict[str, Any]],
                       slot_names: List[str]) -> List[Dict[str, Any]]:
        """Run negotiation for multiple scenarios."""
        results = []
        for scenario in scenarios:
            result = self.forward(scenario, slot_names)
            results.append(result)
        return results


def create_model(num_slots: int = 40) -> SchedulerModel:
    """Factory function to create a scheduler model."""
    return SchedulerModel(num_slots=num_slots)
